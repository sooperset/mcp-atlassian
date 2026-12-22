"""Unit tests for the PagesMixin class."""

from unittest.mock import ANY, MagicMock, PropertyMock, patch

import pytest
from atlassian.errors import ApiError
from requests.exceptions import ConnectionError, HTTPError

from mcp_atlassian.confluence.pages import PagesMixin
from mcp_atlassian.confluence.utils import extract_emoji_from_property
from mcp_atlassian.models.confluence import ConfluencePage


class TestPagesMixin:
    """Tests for the PagesMixin class."""

    @pytest.fixture
    def pages_mixin(self, confluence_client):
        """Create a PagesMixin instance for testing."""
        # PagesMixin inherits from ConfluenceClient, so we need to create it properly
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = PagesMixin()
            # Copy the necessary attributes from our mocked client
            mixin.confluence = confluence_client.confluence
            mixin.config = confluence_client.config
            mixin.preprocessor = confluence_client.preprocessor
            # Existing v1 page-read tests cover Server/DC. Cloud reads go
            # through v2 and are covered separately.
            mixin.config.url = "https://confluence.example.com"
            mixin.config.auth_type = "pat"
            mixin.config.personal_token = "test_pat"
            return mixin

    def test_get_page_content(self, pages_mixin):
        """Test getting page content by ID."""
        # Arrange
        page_id = "987654321"
        pages_mixin.config.url = "https://confluence.example.com"

        # Act
        result = pages_mixin.get_page_content(page_id, convert_to_markdown=True)

        # Assert
        pages_mixin.confluence.get_page_by_id.assert_called_once_with(
            page_id=page_id,
            expand="body.storage,version,space,children.attachment,history",
        )

        # Verify result structure
        assert isinstance(result, ConfluencePage)
        assert result.id == "987654321"
        assert result.title == "Example Meeting Notes"

        # Test space information
        assert result.space is not None
        assert result.space.key == "PROJ"

        # Use direct attributes instead of backward compatibility
        assert result.content == "Processed Markdown"
        assert result.id == page_id
        assert result.title == "Example Meeting Notes"
        assert result.space.key == "PROJ"
        assert result.url is not None

        # Test version information
        assert result.version is not None
        assert result.version.number == 1

        # Test attachments
        assert result.attachments is not None
        assert len(result.attachments) == 2
        assert result.attachments[0].id is not None
        assert result.attachments[1].id is not None

    def test_get_page_ancestors(self, pages_mixin):
        """Test getting page ancestors (parent pages)."""
        # Arrange
        page_id = "987654321"
        pages_mixin.config.url = "https://confluence.example.com"

        # Mock the ancestors API response
        ancestors_data = [
            {
                "id": "123456789",
                "title": "Parent Page",
                "type": "page",
                "status": "current",
                "space": {"key": "PROJ", "name": "Project Space"},
            },
            {
                "id": "111222333",
                "title": "Grandparent Page",
                "type": "page",
                "status": "current",
                "space": {"key": "PROJ", "name": "Project Space"},
            },
        ]
        pages_mixin.confluence.get_page_ancestors.return_value = ancestors_data

        # Act
        result = pages_mixin.get_page_ancestors(page_id)

        # Assert
        pages_mixin.confluence.get_page_ancestors.assert_called_once_with(page_id)

        # Verify result structure
        assert isinstance(result, list)
        assert len(result) == 2

        # Test first ancestor (parent)
        assert isinstance(result[0], ConfluencePage)
        assert result[0].id == "123456789"
        assert result[0].title == "Parent Page"
        assert result[0].space.key == "PROJ"

        # Test second ancestor (grandparent)
        assert isinstance(result[1], ConfluencePage)
        assert result[1].id == "111222333"
        assert result[1].title == "Grandparent Page"

    def test_get_page_ancestors_empty(self, pages_mixin):
        """Test getting ancestors when there are none (top-level page)."""
        # Arrange
        page_id = "987654321"
        pages_mixin.confluence.get_page_ancestors.return_value = []

        # Act
        result = pages_mixin.get_page_ancestors(page_id)

        # Assert
        assert isinstance(result, list)
        assert len(result) == 0

    def test_get_page_ancestors_error(self, pages_mixin):
        """Test error handling when getting ancestors."""
        # Arrange
        page_id = "987654321"
        pages_mixin.confluence.get_page_ancestors.side_effect = Exception("API Error")

        # Act
        result = pages_mixin.get_page_ancestors(page_id)

        # Assert - should return empty list on error, not raise exception
        assert isinstance(result, list)
        assert len(result) == 0

    def test_get_page_content_html_preserves_raw_storage(self, pages_mixin):
        """Test getting page content preserves raw Confluence storage format."""
        pages_mixin.config.url = "https://confluence.example.com"
        raw_storage_content = (
            '<ac:figure><ri:attachment ri:filename="diagram.png" /></ac:figure>'
        )
        page = pages_mixin.confluence.get_page_by_id.return_value
        pages_mixin.confluence.get_page_by_id.return_value = {
            **page,
            "body": {
                **page["body"],
                "storage": {
                    **page["body"]["storage"],
                    "value": raw_storage_content,
                },
            },
        }

        # Act
        result = pages_mixin.get_page_content("987654321", convert_to_markdown=False)

        # Assert raw storage content is returned, not processed HTML
        assert result.content == raw_storage_content
        pages_mixin.preprocessor.process_html_content.assert_not_called()

    @pytest.mark.parametrize("read_path", ["id", "title", "history", "space"])
    @pytest.mark.parametrize(
        "reference", ['ri:userkey="dc-user"', 'ri:account-id="cloud-user"']
    )
    def test_raw_reads_preserve_mentions_and_macros(
        self, pages_mixin, read_path, reference
    ):
        storage = (
            '<ac:structured-macro ac:name="info"><ac:rich-text-body>\n'
            f"<p>Owner: <ac:link><ri:user {reference} /></ac:link></p>\n"
            '<ac:structured-macro ac:name="code"><ac:plain-text-body>'
            "<![CDATA[<xml>unmodified</xml>]]></ac:plain-text-body>"
            "</ac:structured-macro></ac:rich-text-body></ac:structured-macro>"
        )
        page = {
            "id": "123",
            "title": "Owners",
            "space": {"key": "TEST"},
            "version": {"number": 3},
            "body": {"storage": {"value": storage}},
        }
        pages_mixin.confluence.get_page_by_id.return_value = page
        pages_mixin.confluence.get_page_by_title.return_value = page
        pages_mixin.confluence.get_all_pages_from_space.return_value = [page]
        pages_mixin.preprocessor.process_html_content.return_value = (
            "<p>Owner: @Alice Smith</p>",
            "Owner: @Alice Smith",
        )
        if read_path == "id":
            result = pages_mixin.get_page_content("123", convert_to_markdown=False)
        elif read_path == "title":
            result = pages_mixin.get_page_by_title(
                "TEST", "Owners", convert_to_markdown=False
            )
        elif read_path == "history":
            result = pages_mixin.get_page_history("123", 3, convert_to_markdown=False)
        else:
            result = pages_mixin.get_space_pages("TEST", convert_to_markdown=False)[0]
        assert result.content == storage
        assert result.to_simplified_dict()["content"] == {
            "value": storage,
            "format": "storage",
        }
        pages_mixin.preprocessor.process_html_content.assert_not_called()

    def test_read_update_read_storage_preserves_mentions(self, pages_mixin):
        storage = '<p>Owner: <ac:link><ri:user ri:userkey="dc-user" /></ac:link></p>'
        page = {
            "id": "123",
            "title": "Owners",
            "space": {"key": "TEST"},
            "version": {"number": 3},
            "body": {"storage": {"value": storage}},
        }
        pages_mixin.confluence.get_page_by_id.return_value = page

        def update(**kwargs):
            assert kwargs["representation"] == "storage"
            page["body"]["storage"]["value"] = kwargs["body"]
            page["version"]["number"] += 1

        pages_mixin.confluence.update_page.side_effect = update
        first = pages_mixin.get_page_content("123", convert_to_markdown=False)
        edited = first.content + "<p>New paragraph</p>"
        pages_mixin.update_page(
            "123", "Owners", edited, is_markdown=False, content_representation="storage"
        )
        pages_mixin.preprocessor.process_html_content.reset_mock()
        saved = pages_mixin.get_page_content("123", convert_to_markdown=False)
        assert saved.content == edited
        assert 'ri:userkey="dc-user"' in saved.content
        pages_mixin.preprocessor.markdown_to_confluence_storage.assert_not_called()
        pages_mixin.preprocessor.process_html_content.assert_not_called()

    def test_get_page_by_title_success(self, pages_mixin):
        """Test getting a page by title when it exists."""
        # Setup
        space_key = "DEMO"
        title = "Example Page"

        # Mock getting the page by title
        pages_mixin.confluence.get_page_by_title.return_value = {
            "id": "987654321",
            "title": title,
            "space": {"key": space_key},
            "body": {"storage": {"value": "<p>Example content</p>"}},
            "version": {"number": 1},
        }

        # Mock the HTML processing
        pages_mixin.preprocessor.process_html_content.return_value = (
            "<p>Processed HTML</p>",
            "Processed Markdown",
        )

        # Call the method
        result = pages_mixin.get_page_by_title(space_key, title)

        # Verify API calls
        pages_mixin.confluence.get_page_by_title.assert_called_once_with(
            space_key, title, expand="body.storage,version"
        )

        # Verify result
        assert result.id == "987654321"
        assert result.title == title
        assert result.content == "Processed Markdown"

    def test_get_page_by_title_supports_v5_space_key(self, pages_mixin):
        """Use the positional space argument accepted by v4 and v5."""
        page = {
            "id": "987654321",
            "title": "Example Page",
            "space": {"key": "DEMO"},
            "body": {"storage": {"value": "<p>Example content</p>"}},
            "version": {"number": 1},
        }

        def get_page_by_title_v5(space_key, title, **kwargs):
            assert space_key == "DEMO"
            assert title == "Example Page"
            assert kwargs == {"expand": "body.storage,version"}
            return {"results": [page]}

        pages_mixin.confluence.get_page_by_title.side_effect = get_page_by_title_v5
        pages_mixin.preprocessor.process_html_content.return_value = (
            "<p>Processed HTML</p>",
            "Processed Markdown",
        )

        result = pages_mixin.get_page_by_title("DEMO", "Example Page")

        assert result is not None
        assert result.id == "987654321"

    def test_get_page_by_title_preserves_raw_storage(self, pages_mixin):
        """Test raw storage is preserved when a page is looked up by title."""
        space_key = "DEMO"
        title = "Page With Macro"
        raw_storage_content = (
            '<ac:structured-macro ac:name="status">'
            '<ac:parameter ac:name="title">READY</ac:parameter>'
            "</ac:structured-macro>"
        )
        pages_mixin.confluence.get_page_by_title.return_value = {
            "id": "987654321",
            "title": title,
            "space": {"key": space_key},
            "body": {"storage": {"value": raw_storage_content}},
            "version": {"number": 1},
        }

        result = pages_mixin.get_page_by_title(
            space_key, title, convert_to_markdown=False
        )

        assert result is not None
        assert result.content == raw_storage_content
        pages_mixin.preprocessor.process_html_content.assert_not_called()

    def test_get_page_by_title_space_not_found(self, pages_mixin):
        """Test getting a page when the space doesn't exist."""
        # Arrange - API returns None when space doesn't exist
        pages_mixin.confluence.get_page_by_title.return_value = None

        # Act
        result = pages_mixin.get_page_by_title("NONEXISTENT", "Page Title")

        # Assert
        assert result is None
        pages_mixin.confluence.get_page_by_title.assert_called_once_with(
            "NONEXISTENT", "Page Title", expand="body.storage,version"
        )

    def test_get_page_by_title_page_not_found(self, pages_mixin):
        """Test getting a page that doesn't exist."""
        # Arrange
        pages_mixin.confluence.get_page_by_title.return_value = None

        # Act
        result = pages_mixin.get_page_by_title("PROJ", "Nonexistent Page")

        # Assert
        assert result is None
        pages_mixin.confluence.get_page_by_title.assert_called_once_with(
            "PROJ", "Nonexistent Page", expand="body.storage,version"
        )

    def test_get_page_by_title_error_handling(self, pages_mixin):
        """Test error handling in get_page_by_title."""
        # Arrange
        pages_mixin.confluence.get_page_by_title.side_effect = KeyError("Missing key")

        # Act
        result = pages_mixin.get_page_by_title("PROJ", "Page Title")

        # Assert
        assert result is None

    def test_get_space_pages(self, pages_mixin):
        """Test getting all pages from a space."""
        # Arrange
        space_key = "PROJ"
        pages_mixin.config.url = "https://example.atlassian.net/wiki"

        # Act
        results = pages_mixin.get_space_pages(
            space_key, start=0, limit=10, convert_to_markdown=True
        )

        # Assert
        pages_mixin.confluence.get_all_pages_from_space.assert_called_once_with(
            space_key, start=0, limit=10, expand="body.storage"
        )

        # Verify results
        assert len(results) == 2  # Mock has 2 pages

        # Verify each result is a ConfluencePage
        for result in results:
            assert isinstance(result, ConfluencePage)
            assert result.content == "Processed Markdown"
            assert result.space is not None
            assert result.space.key == "PROJ"

        # Verify individual pages
        assert results[0].id == "123456789"  # First page ID from mock
        assert results[0].title == "Sample Research Paper Title"

        # Verify the second page
        assert results[1].id == "987654321"  # Second page ID from mock
        assert results[1].title == "Example Meeting Notes"

    def test_get_space_pages_supports_v5_space_key(self, pages_mixin):
        """Use the positional space argument accepted by v4 and v5."""

        def get_all_pages_from_space_v5(space_key, **kwargs):
            assert space_key == "PROJ"
            assert kwargs == {
                "start": 0,
                "limit": 10,
                "expand": "body.storage",
            }
            return [
                {
                    "id": "123456789",
                    "title": "Example Page",
                    "body": {"storage": {"value": "<p>Example content</p>"}},
                }
            ]

        pages_mixin.confluence.get_all_pages_from_space.side_effect = (
            get_all_pages_from_space_v5
        )
        pages_mixin.preprocessor.process_html_content.return_value = (
            "<p>Processed HTML</p>",
            "Processed Markdown",
        )

        results = pages_mixin.get_space_pages("PROJ")

        assert len(results) == 1
        assert results[0].id == "123456789"

    def test_create_page_success(self, pages_mixin):
        """Test creating a new page."""
        # Arrange
        space_key = "PROJ"
        title = "New Test Page"
        body = "<p>Test content</p>"
        parent_id = "987654321"

        # Mock get_page_content to return a ConfluencePage
        with patch.object(
            pages_mixin,
            "get_page_content",
            return_value=ConfluencePage(
                id="123456789",
                title=title,
                content="Page content",
                space={"key": space_key, "name": "Project"},
            ),
        ):
            # Act - specify is_markdown=False since we're directly providing storage format
            result = pages_mixin.create_page(
                space_key, title, body, parent_id, is_markdown=False
            )

            # Assert
            pages_mixin.confluence.create_page.assert_called_once_with(
                space=space_key,
                title=title,
                body=body,
                parent_id=parent_id,
                representation="storage",
            )

            # Verify result is a ConfluencePage
            assert isinstance(result, ConfluencePage)
            assert result.id == "123456789"
            assert result.title == title
            assert result.content == "Page content"

    def test_create_page_with_live_subtype_uses_v2_for_cloud_basic_auth(
        self, pages_mixin
    ):
        """Test creating a Live Doc uses the v2 API for Cloud basic auth."""
        pages_mixin.config.url = "https://example.atlassian.net/wiki"
        pages_mixin.config.auth_type = "basic"
        space_key = "PROJ"
        title = "Live Doc Test Page"
        body = "<p>Live content</p>"
        parent_id = "987654321"

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.create_page.return_value = {
                "id": "live_123456789",
                "title": title,
                "subtype": "live",
            }

            with patch.object(
                pages_mixin,
                "get_page_content",
                return_value=ConfluencePage(
                    id="live_123456789",
                    title=title,
                    content="Live page content",
                    space={"key": space_key, "name": "Project"},
                ),
            ):
                result = pages_mixin.create_page(
                    space_key,
                    title,
                    body,
                    parent_id,
                    is_markdown=False,
                    subtype="live",
                )

                mock_v2_adapter.create_page.assert_called_once_with(
                    space_key=space_key,
                    title=title,
                    body=body,
                    parent_id=parent_id,
                    representation="storage",
                    subtype="live",
                )
                pages_mixin.confluence.create_page.assert_not_called()
                assert isinstance(result, ConfluencePage)
                assert result.id == "live_123456789"

    def test_create_page_error(self, pages_mixin):
        """Test error handling when creating a page."""
        # Arrange
        pages_mixin.confluence.create_page.side_effect = Exception("API Error")

        # Act/Assert
        with pytest.raises(Exception, match="API Error"):
            pages_mixin.create_page("PROJ", "Test Page", "<p>Content</p>")

    def test_create_page_with_wiki_format(self, pages_mixin):
        """Test creating a new page with wiki markup format."""
        # Arrange
        space_key = "PROJ"
        title = "Wiki Format Test Page"
        wiki_body = "h1. This is a heading\n\n* Item 1\n* Item 2"

        # Mock get_page_content to return a ConfluencePage
        with patch.object(
            pages_mixin,
            "get_page_content",
            return_value=ConfluencePage(
                id="wiki123",
                title=title,
                content="Wiki page content",
                space={"key": space_key, "name": "Project"},
            ),
        ):
            # Act - use wiki format
            result = pages_mixin.create_page(
                space_key,
                title,
                wiki_body,
                is_markdown=False,
                content_representation="wiki",
            )

            # Assert
            pages_mixin.confluence.create_page.assert_called_once_with(
                space=space_key,
                title=title,
                body=wiki_body,  # Should be passed as-is
                parent_id=None,
                representation="wiki",  # Should use wiki representation
            )

            # Verify no markdown conversion happened
            pages_mixin.preprocessor.markdown_to_confluence_storage.assert_not_called()

            # Verify result is a ConfluencePage
            assert isinstance(result, ConfluencePage)
            assert result.id == "wiki123"

    def test_update_page_success(self, pages_mixin):
        """Test updating an existing page."""
        # Arrange
        page_id = "987654321"
        title = "Updated Page"
        body = "<p>Updated content</p>"
        is_minor_edit = True
        version_comment = "Updated test"

        # Mock get_page_content to return a document
        mock_document = ConfluencePage(
            id=page_id,
            title=title,
            content="Updated content",
            space={"key": "PROJ", "name": "Project"},
            version={"number": 1},  # Add version information
        )
        with patch.object(pages_mixin, "get_page_content", return_value=mock_document):
            # Act - specify is_markdown=False since we're directly providing storage format
            result = pages_mixin.update_page(
                page_id,
                title,
                body,
                is_minor_edit=is_minor_edit,
                version_comment=version_comment,
                is_markdown=False,
            )

            # Assert
            # Verify update_page was called with the correct arguments
            # We now include type='page' and always_update=True parameters
            pages_mixin.confluence.update_page.assert_called_once_with(
                page_id=page_id,
                title=title,
                body=body,
                type="page",
                representation="storage",
                minor_edit=is_minor_edit,
                version_comment=version_comment,
                always_update=True,
            )

    def test_update_page_blogpost_keeps_content_type(self, pages_mixin):
        """A blog post is updated with type 'blogpost', not 'page' (#668)."""
        page_id = "311203064"
        pages_mixin.confluence.get_page_by_id.return_value = {
            "id": page_id,
            "type": "blogpost",
            "title": "Blog",
        }

        with patch.object(pages_mixin, "get_page_content"):
            pages_mixin.update_page(page_id, "Blog", "<p>x</p>", is_markdown=False)

        pages_mixin.confluence.get_page_by_id.assert_called_once_with(page_id=page_id)
        assert pages_mixin.confluence.update_page.call_args.kwargs["type"] == "blogpost"

    def test_update_page_given_content_type_skips_lookup(self, pages_mixin):
        """A known content type is passed through without fetching the content."""
        with patch.object(pages_mixin, "get_page_content"):
            pages_mixin.update_page(
                "1", "Blog", "<p>x</p>", is_markdown=False, content_type="blogpost"
            )

        pages_mixin.confluence.get_page_by_id.assert_not_called()
        assert pages_mixin.confluence.update_page.call_args.kwargs["type"] == "blogpost"

    def test_update_page_emoji_removal_failure_is_reported(self, pages_mixin):
        """Test that a failed emoji removal prevents returning stale page data."""
        page_id = "987654321"

        with (
            patch.object(
                pages_mixin, "_set_page_emoji", return_value=False
            ) as mock_set,
            patch.object(pages_mixin, "get_page_content") as mock_get,
            pytest.raises(Exception) as exc_info,
        ):
            pages_mixin.update_page(
                page_id,
                "Updated Page",
                "<p>Updated content</p>",
                is_markdown=False,
                emoji="",
            )

        mock_set.assert_called_once_with(page_id, None)
        mock_get.assert_not_called()
        assert str(exc_info.value) == (
            f"Failed to update page {page_id}: Page content was updated, but "
            f"page emoji update failed for page {page_id}"
        )

    def test_update_page_width_reset_failure_is_reported(self, pages_mixin):
        """Test that a failed width reset prevents returning stale page data."""
        page_id = "987654321"

        with (
            patch.object(
                pages_mixin, "_set_page_width", return_value=False
            ) as mock_set,
            patch.object(pages_mixin, "get_page_content") as mock_get,
            pytest.raises(Exception) as exc_info,
        ):
            pages_mixin.update_page(
                page_id,
                "Updated Page",
                "<p>Updated content</p>",
                is_markdown=False,
                page_width="",
            )

        mock_set.assert_called_once_with(page_id, None)
        mock_get.assert_not_called()
        assert str(exc_info.value) == (
            f"Failed to update page {page_id}: Page content was updated, but "
            f"page width update failed for page {page_id}"
        )

    def test_create_page_emoji_failure_is_reported(self, pages_mixin):
        """Test that a failed emoji set prevents reporting a clean creation."""
        page_id = "123456789"
        pages_mixin.confluence.create_page.return_value = {"id": page_id}

        with (
            patch.object(
                pages_mixin, "_set_page_emoji", return_value=False
            ) as mock_set,
            patch.object(pages_mixin, "get_page_content") as mock_get,
            pytest.raises(Exception) as exc_info,
        ):
            pages_mixin.create_page(
                "PROJ",
                "New Page",
                "<p>Content</p>",
                is_markdown=False,
                emoji="\U0001f680",
            )

        mock_set.assert_called_once_with(page_id, "\U0001f680")
        mock_get.assert_not_called()
        assert str(exc_info.value) == (
            f"Failed to create page 'New Page' in space PROJ: Page was created, "
            f"but page emoji update failed for page {page_id}"
        )

    def test_create_page_width_failure_is_reported(self, pages_mixin):
        """Test that a failed width set prevents reporting a clean creation."""
        page_id = "123456789"
        pages_mixin.confluence.create_page.return_value = {"id": page_id}

        with (
            patch.object(
                pages_mixin, "_set_page_width", return_value=False
            ) as mock_set,
            patch.object(pages_mixin, "get_page_content") as mock_get,
            pytest.raises(Exception) as exc_info,
        ):
            pages_mixin.create_page(
                "PROJ",
                "New Page",
                "<p>Content</p>",
                is_markdown=False,
                page_width="full-width",
            )

        mock_set.assert_called_once_with(page_id, "full-width")
        mock_get.assert_not_called()
        assert str(exc_info.value) == (
            f"Failed to create page 'New Page' in space PROJ: Page was created, "
            f"but page width update failed for page {page_id}"
        )

    def test_update_page_error(self, pages_mixin):
        """Test error handling when updating a page."""
        # Arrange
        pages_mixin.confluence.update_page.side_effect = Exception("API Error")

        # Act/Assert
        with pytest.raises(Exception, match="Failed to update page"):
            pages_mixin.update_page("987654321", "Test Page", "<p>Content</p>")

    def test_update_page_with_wiki_format(self, pages_mixin):
        """Test updating a page with wiki markup format."""
        # Arrange
        page_id = "wiki987"
        title = "Updated Wiki Page"
        wiki_body = "h1. Updated Heading\n\n||Header 1||Header 2||\n|Cell 1|Cell 2|"
        version_comment = "Wiki format update"

        # Mock get_page_content to return a document
        mock_document = ConfluencePage(
            id=page_id,
            title=title,
            content="Updated wiki content",
            space={"key": "PROJ", "name": "Project"},
            version={"number": 2},
        )
        with patch.object(pages_mixin, "get_page_content", return_value=mock_document):
            # Act - use wiki format
            result = pages_mixin.update_page(
                page_id,
                title,
                wiki_body,
                version_comment=version_comment,
                is_markdown=False,
                content_representation="wiki",
            )

            # Assert
            pages_mixin.confluence.update_page.assert_called_once_with(
                page_id=page_id,
                title=title,
                body=wiki_body,  # Should be passed as-is
                type="page",
                representation="wiki",  # Should use wiki representation
                minor_edit=False,
                version_comment=version_comment,
                always_update=True,
            )

            # Verify no markdown conversion happened
            pages_mixin.preprocessor.markdown_to_confluence_storage.assert_not_called()

            # Verify result is a ConfluencePage
            assert isinstance(result, ConfluencePage)
            assert result.id == page_id

    def test_delete_page_success(self, pages_mixin):
        """Test successfully deleting a page."""
        # Arrange
        page_id = "987654321"
        pages_mixin.confluence.remove_page.return_value = True

        # Act
        result = pages_mixin.delete_page(page_id)

        # Assert
        pages_mixin.confluence.remove_page.assert_called_once_with(page_id=page_id)
        assert result is True

    def test_delete_page_error(self, pages_mixin):
        """Test error handling when deleting a page."""
        # Arrange
        page_id = "987654321"
        pages_mixin.confluence.remove_page.side_effect = Exception("API Error")

        # Act/Assert
        with pytest.raises(Exception, match="Failed to delete page"):
            pages_mixin.delete_page(page_id)

    def test_get_page_children_success(self, pages_mixin):
        """Test successfully getting child pages and folders."""
        # Arrange
        parent_id = "123456"
        pages_mixin.config.url = "https://confluence.example.com"

        # Mock the response from get_page_child_by_type for pages
        child_pages_data = {
            "results": [
                {
                    "id": "789012",
                    "title": "Child Page 1",
                    "type": "page",
                    "space": {"key": "DEMO"},
                    "version": {"number": 1},
                },
                {
                    "id": "345678",
                    "title": "Child Page 2",
                    "type": "page",
                    "space": {"key": "DEMO"},
                    "version": {"number": 3},
                },
            ]
        }
        # Mock the response for folders
        child_folders_data = {
            "results": [
                {
                    "id": "111222",
                    "title": "Child Folder 1",
                    "type": "folder",
                    "space": {"key": "DEMO"},
                    "version": {"number": 1},
                },
            ]
        }

        # Mock to return pages first, then folders
        pages_mixin.confluence.get_page_child_by_type.side_effect = [
            child_pages_data,
            child_folders_data,
        ]

        # Act
        results = pages_mixin.get_page_children(
            page_id=parent_id, limit=10, expand="version"
        )

        # Assert - should be called twice (once for pages, once for folders)
        assert pages_mixin.confluence.get_page_child_by_type.call_count == 2

        # Verify the results include both pages and folders
        assert len(results) == 3
        assert isinstance(results[0], ConfluencePage)
        assert results[0].id == "789012"
        assert results[0].title == "Child Page 1"
        assert results[1].id == "345678"
        assert results[1].title == "Child Page 2"
        assert results[2].id == "111222"
        assert results[2].title == "Child Folder 1"

    def test_get_page_children_default_expands_history(self, pages_mixin):
        """Test default child lookup requests and returns page metadata."""
        parent_id = "123456"
        pages_mixin.config.url = "https://confluence.example.com"
        pages_mixin.confluence.get_page_child_by_type.return_value = {
            "results": [
                {
                    "id": "789012",
                    "title": "Child Page With Metadata",
                    "type": "page",
                    "space": {"key": "DEMO"},
                    "history": {
                        "createdDate": "2026-07-27T16:40:47.000+0200",
                        "lastUpdated": {"when": "2026-08-17T13:19:17.000+0200"},
                        "createdBy": {"displayName": "Page Author"},
                    },
                    "version": {
                        "number": 3,
                        "when": "2026-08-18T09:00:00.000+0200",
                    },
                }
            ]
        }

        results = pages_mixin.get_page_children(
            page_id=parent_id, include_folders=False
        )

        pages_mixin.confluence.get_page_child_by_type.assert_called_once_with(
            page_id=parent_id,
            type="page",
            start=0,
            limit=25,
            expand="version,history",
        )
        assert len(results) == 1
        assert results[0].created == "2026-07-27T16:40:47.000+0200"
        assert results[0].updated == "2026-08-17T13:19:17.000+0200"
        assert results[0].author is not None
        assert results[0].author.display_name == "Page Author"

    def test_get_page_children_without_folders(self, pages_mixin):
        """Test getting child pages only (without folders)."""
        # Arrange
        parent_id = "123456"
        pages_mixin.config.url = "https://confluence.example.com"

        # Mock the response from get_page_child_by_type
        child_pages_data = {
            "results": [
                {
                    "id": "789012",
                    "title": "Child Page 1",
                    "space": {"key": "DEMO"},
                    "version": {"number": 1},
                },
            ]
        }
        pages_mixin.confluence.get_page_child_by_type.return_value = child_pages_data

        # Act
        results = pages_mixin.get_page_children(
            page_id=parent_id, limit=10, expand="version", include_folders=False
        )

        # Assert - should only be called once (for pages only)
        pages_mixin.confluence.get_page_child_by_type.assert_called_once_with(
            page_id=parent_id, type="page", start=0, limit=10, expand="version"
        )

        # Verify the results
        assert len(results) == 1
        assert results[0].id == "789012"

    def test_get_page_children_with_content(self, pages_mixin):
        """Test getting child pages with content."""
        # Arrange
        parent_id = "123456"
        pages_mixin.config.url = "https://confluence.example.com"

        # Mock the response with body content
        child_pages_data = {
            "results": [
                {
                    "id": "789012",
                    "title": "Child Page With Content",
                    "space": {"key": "DEMO"},
                    "version": {"number": 1},
                    "body": {"storage": {"value": "<p>This is some content</p>"}},
                }
            ]
        }
        # Mock empty folders response
        child_folders_data = {"results": []}

        pages_mixin.confluence.get_page_child_by_type.side_effect = [
            child_pages_data,
            child_folders_data,
        ]

        # Mock the preprocessor
        pages_mixin.preprocessor.process_html_content.return_value = (
            "<p>Processed HTML</p>",
            "Processed Markdown",
        )

        # Act
        results = pages_mixin.get_page_children(
            page_id=parent_id, expand="body.storage", convert_to_markdown=True
        )

        # Assert
        assert len(results) == 1
        assert results[0].content == "Processed Markdown"
        pages_mixin.preprocessor.process_html_content.assert_called_once_with(
            "<p>This is some content</p>",
            space_key="DEMO",
            confluence_client=ANY,
            content_id="789012",
        )

    def test_get_page_children_empty(self, pages_mixin):
        """Test getting child pages when there are none."""
        # Arrange
        parent_id = "123456"
        pages_mixin.config.url = "https://confluence.example.com"

        # Mock empty response for both pages and folders
        pages_mixin.confluence.get_page_child_by_type.return_value = {"results": []}

        # Act
        results = pages_mixin.get_page_children(page_id=parent_id)

        # Assert
        assert len(results) == 0

    def test_get_page_children_error(self, pages_mixin):
        """Test error handling when getting child pages."""
        # Arrange
        parent_id = "123456"
        pages_mixin.config.url = "https://confluence.example.com"

        # Mock an exception on the first call (pages)
        pages_mixin.confluence.get_page_child_by_type.side_effect = Exception(
            "API Error"
        )

        # Act/Assert
        with pytest.raises(Exception, match="API Error"):
            pages_mixin.get_page_children(page_id=parent_id)

    def test_get_page_children_cloud_uses_v2_direct_children(self, pages_mixin):
        """Test Cloud OAuth child lookup uses the v2 direct-children endpoint."""
        parent_id = "123456"
        pages_mixin.config = MagicMock(url="https://example.atlassian.net/wiki")
        pages_mixin.config.auth_type = "oauth"
        pages_mixin.config.is_cloud = True

        mock_v2_adapter = MagicMock()
        mock_v2_adapter.get_page_direct_children.return_value = {
            "results": [
                {
                    "id": "789012",
                    "title": "Child Page 1",
                    "type": "page",
                    "space": {"id": "42", "key": "TEST", "name": "Test Space"},
                    "spaceId": "42",
                    "status": "current",
                },
                {
                    "id": "111222",
                    "title": "Child Folder 1",
                    "type": "folder",
                    "space": {"id": "42", "key": "TEST", "name": "Test Space"},
                    "spaceId": "42",
                    "status": "current",
                },
            ]
        }

        with patch.object(
            PagesMixin, "_page_children_v2_adapter", new_callable=PropertyMock
        ) as mock_prop:
            mock_prop.return_value = mock_v2_adapter
            results = pages_mixin.get_page_children(page_id=parent_id, limit=10)

        mock_v2_adapter.get_page_direct_children.assert_called_once_with(
            page_id=parent_id,
            limit=10,
            cursor=None,
        )
        assert len(results) == 2
        assert results[0].type == "page"
        assert results[1].type == "folder"
        assert results[0].space is not None
        assert results[0].space.key == "TEST"
        assert results[0].space.name == "Test Space"
        assert results[0].url == (
            "https://example.atlassian.net/wiki/spaces/TEST/pages/789012"
        )

    def test_get_page_children_cloud_basic_uses_v2_direct_children(self, pages_mixin):
        """Test all Cloud auth modes use the v2 direct-children endpoint."""
        parent_id = "123456"
        pages_mixin.config = MagicMock(url="https://example.atlassian.net/wiki")
        pages_mixin.config.auth_type = "basic"
        pages_mixin.config.is_cloud = True
        pages_mixin.confluence.url = "https://example.atlassian.net/wiki"

        mock_v2_adapter = MagicMock()
        mock_v2_adapter.get_page_direct_children.return_value = {
            "results": [
                {
                    "id": "789012",
                    "title": "Child Page 1",
                    "type": "page",
                    "space": {"id": "42", "key": "TEST", "name": "Test Space"},
                    "spaceId": "42",
                    "status": "current",
                }
            ]
        }

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter",
            return_value=mock_v2_adapter,
        ) as adapter_cls:
            results = pages_mixin.get_page_children(page_id=parent_id, limit=10)

        adapter_cls.assert_called_once_with(
            session=pages_mixin.confluence._session,
            base_url="https://example.atlassian.net/wiki",
        )
        mock_v2_adapter.get_page_direct_children.assert_called_once_with(
            page_id=parent_id,
            limit=10,
            cursor=None,
        )
        pages_mixin.confluence.get_page_child_by_type.assert_not_called()
        assert len(results) == 1
        assert results[0].id == "789012"

    def test_get_page_children_cloud_filters_folders_when_disabled(self, pages_mixin):
        """Test Cloud OAuth child lookup filters folders client-side."""
        pages_mixin.config = MagicMock(url="https://example.atlassian.net/wiki")
        pages_mixin.config.auth_type = "oauth"
        pages_mixin.config.is_cloud = True

        mock_v2_adapter = MagicMock()
        mock_v2_adapter.get_page_direct_children.return_value = {
            "results": [
                {"id": "1", "title": "Page Child", "type": "page"},
                {"id": "2", "title": "Folder Child", "type": "folder"},
            ]
        }

        with patch.object(
            PagesMixin, "_page_children_v2_adapter", new_callable=PropertyMock
        ) as mock_prop:
            mock_prop.return_value = mock_v2_adapter
            results = pages_mixin.get_page_children(
                page_id="123456", include_folders=False
            )

        assert len(results) == 1
        assert results[0].type == "page"

    def test_get_page_children_cloud_filters_to_pages_and_folders(self, pages_mixin):
        """Test v2 direct children keep the tool scoped to pages and folders."""
        pages_mixin.config = MagicMock(url="https://example.atlassian.net/wiki")
        pages_mixin.config.auth_type = "oauth"
        pages_mixin.config.is_cloud = True

        mock_v2_adapter = MagicMock()
        mock_v2_adapter.get_page_direct_children.return_value = {
            "results": [
                {"id": "1", "title": "Page Child", "type": "page"},
                {"id": "2", "title": "Database Child", "type": "database"},
                {"id": "3", "title": "Folder Child", "type": "folder"},
                {"id": "4", "title": "Whiteboard Child", "type": "whiteboard"},
            ]
        }

        with patch.object(
            PagesMixin, "_page_children_v2_adapter", new_callable=PropertyMock
        ) as mock_prop:
            mock_prop.return_value = mock_v2_adapter
            results = pages_mixin.get_page_children(page_id="123456")

        assert [page.id for page in results] == ["1", "3"]
        assert [page.type for page in results] == ["page", "folder"]

    def test_get_page_children_cloud_emulates_start_with_v2_cursor(self, pages_mixin):
        """Test numeric start pagination is translated to v2 cursor traversal."""
        pages_mixin.config = MagicMock(url="https://example.atlassian.net/wiki")
        pages_mixin.config.auth_type = "oauth"
        pages_mixin.config.is_cloud = True

        mock_v2_adapter = MagicMock()
        mock_v2_adapter.get_page_direct_children.side_effect = [
            {
                "results": [
                    {"id": "1", "title": "First", "type": "page"},
                    {"id": "2", "title": "Second", "type": "page"},
                ],
                "_links": {
                    "next": ("/wiki/api/v2/pages/123456/direct-children?cursor=abc123")
                },
            },
            {
                "results": [
                    {"id": "3", "title": "Third", "type": "page"},
                    {"id": "4", "title": "Fourth", "type": "page"},
                ],
            },
        ]

        with patch.object(
            PagesMixin, "_page_children_v2_adapter", new_callable=PropertyMock
        ) as mock_prop:
            mock_prop.return_value = mock_v2_adapter
            results = pages_mixin.get_page_children(page_id="123456", start=1, limit=2)

        assert [page.id for page in results] == ["2", "3"]
        assert mock_v2_adapter.get_page_direct_children.call_args_list[0].kwargs == {
            "page_id": "123456",
            "limit": 2,
            "cursor": None,
        }
        assert mock_v2_adapter.get_page_direct_children.call_args_list[1].kwargs == {
            "page_id": "123456",
            "limit": 2,
            "cursor": "abc123",
        }

    def test_get_page_children_cloud_fetches_page_content_when_requested(
        self, pages_mixin
    ):
        """Test v2 direct children fetch page details when body content is requested."""
        pages_mixin.config = MagicMock(url="https://example.atlassian.net/wiki")
        pages_mixin.config.auth_type = "oauth"
        pages_mixin.config.is_cloud = True

        mock_v2_adapter = MagicMock()
        mock_v2_adapter.get_page_direct_children.return_value = {
            "results": [
                {
                    "id": "789012",
                    "title": "Child Page",
                    "type": "page",
                    "space": {"id": "42", "key": "TEST", "name": "Test Space"},
                    "spaceId": "42",
                    "status": "current",
                }
            ]
        }
        mock_v2_adapter.get_page.return_value = {
            "id": "789012",
            "title": "Child Page",
            "type": "page",
            "space": {"id": "42", "key": "TEST", "name": "Test Space"},
            "body": {"storage": {"value": "<p>Cloud content</p>"}},
            "version": {"number": 1},
        }
        pages_mixin.preprocessor.process_html_content.return_value = (
            "<p>Cloud content</p>",
            "Cloud content",
        )

        with patch.object(
            PagesMixin, "_page_children_v2_adapter", new_callable=PropertyMock
        ) as mock_prop:
            mock_prop.return_value = mock_v2_adapter
            results = pages_mixin.get_page_children(
                page_id="123456", expand="body.storage"
            )

        assert len(results) == 1
        assert results[0].content == "Cloud content"
        mock_v2_adapter.get_page.assert_called_once_with(
            page_id="789012",
            expand="body.storage,version,space",
        )
        pages_mixin.preprocessor.process_html_content.assert_called_once_with(
            "<p>Cloud content</p>",
            space_key="TEST",
            confluence_client=ANY,
            content_id="789012",
        )

    def test_get_page_children_cloud_partial_space_uses_expandable_fallback(
        self, pages_mixin
    ):
        """Test partial space payloads still produce correct Cloud space metadata."""
        pages_mixin.config = MagicMock(url="https://example.atlassian.net/wiki")
        pages_mixin.config.auth_type = "oauth"
        pages_mixin.config.is_cloud = True

        mock_v2_adapter = MagicMock()
        mock_v2_adapter.get_page_direct_children.return_value = {
            "results": [
                {
                    "id": "2645262347",
                    "title": "AS_008 Import",
                    "type": "page",
                    "status": "current",
                    "space": {"id": "42"},
                    "_expandable": {"space": "/rest/api/space/IOT"},
                }
            ]
        }

        with patch.object(
            PagesMixin, "_page_children_v2_adapter", new_callable=PropertyMock
        ) as mock_prop:
            mock_prop.return_value = mock_v2_adapter
            results = pages_mixin.get_page_children(page_id="123456")

        assert len(results) == 1
        assert results[0].space is not None
        assert results[0].space.key == "IOT"
        assert results[0].url == (
            "https://example.atlassian.net/wiki/spaces/IOT/pages/2645262347"
        )

    def test_get_page_children_folder_error_graceful(self, pages_mixin):
        """Test that folder fetch errors don't fail the whole operation."""
        # Arrange
        parent_id = "123456"
        pages_mixin.config.url = "https://confluence.example.com"

        # Mock pages success, folders failure
        child_pages_data = {
            "results": [
                {
                    "id": "789012",
                    "title": "Child Page 1",
                    "space": {"key": "DEMO"},
                    "version": {"number": 1},
                },
            ]
        }
        pages_mixin.confluence.get_page_child_by_type.side_effect = [
            child_pages_data,
            Exception("Folder API not supported"),
        ]

        # Act
        results = pages_mixin.get_page_children(page_id=parent_id)

        # Assert - should still return pages even if folder fetch fails
        assert len(results) == 1
        assert results[0].id == "789012"

    def test_get_page_success(self, pages_mixin):
        """Test successful page retrieval."""
        # Setup
        page_id = "12345"
        page_data = {
            "id": page_id,
            "title": "Test Page",
            "body": {"storage": {"value": "<p>Test content</p>"}},
            "version": {"number": 1},
            "space": {"key": "TEST", "name": "Test Space"},
        }
        pages_mixin.confluence.get_page_by_id.return_value = page_data

        # Mock the preprocessor
        pages_mixin.preprocessor.process_html_content.return_value = (
            "<p>Processed HTML</p>",
            "Processed content",
        )

        # Call the method
        result = pages_mixin.get_page_content(page_id)

        # Verify the API call
        pages_mixin.confluence.get_page_by_id.assert_called_once_with(
            page_id=page_id,
            expand="body.storage,version,space,children.attachment,history",
        )

        # Verify the result
        assert result.id == page_id
        assert result.title == "Test Page"
        assert result.content == "Processed content"
        assert (
            result.version.number == 1
        )  # Compare version number instead of the whole object
        assert result.space.key == "TEST"
        assert result.space.name == "Test Space"

    def test_create_page_with_markdown(self, pages_mixin):
        """Test creating a new page with markdown content."""
        # Arrange
        space_key = "PROJ"
        title = "New Test Page"
        markdown_body = "# Test Heading\n\nThis is *markdown* content."
        parent_id = "987654321"
        storage_format = (
            "<h1>Test Heading</h1><p>This is <em>markdown</em> content.</p>"
        )

        # Mock the markdown conversion
        pages_mixin.preprocessor.markdown_to_confluence_storage.return_value = (
            storage_format
        )

        # Mock get_page_content to return a ConfluencePage
        with patch.object(
            pages_mixin,
            "get_page_content",
            return_value=ConfluencePage(
                id="123456789",
                title=title,
                content="Converted content",
                space={"key": space_key, "name": "Project"},
            ),
        ):
            # Act
            result = pages_mixin.create_page(
                space_key=space_key,
                title=title,
                body=markdown_body,
                parent_id=parent_id,
                is_markdown=True,
            )

            # Assert
            # Verify markdown was converted
            pages_mixin.preprocessor.markdown_to_confluence_storage.assert_called_once_with(
                markdown_body, enable_heading_anchors=False, table_layout=None
            )

            # Verify create_page was called with the converted content
            pages_mixin.confluence.create_page.assert_called_once_with(
                space=space_key,
                title=title,
                body=storage_format,
                parent_id=parent_id,
                representation="storage",
            )

            # Verify result
            assert isinstance(result, ConfluencePage)
            assert result.id == "123456789"
            assert result.title == title

    def test_create_page_with_storage_format(self, pages_mixin):
        """Test creating a page with pre-converted storage format content."""
        # Arrange
        space_key = "PROJ"
        title = "New Test Page"
        storage_body = "<p>Already in storage format</p>"

        # Mock get_page_content
        with patch.object(
            pages_mixin,
            "get_page_content",
            return_value=ConfluencePage(id="123456789", title=title),
        ):
            # Act
            result = pages_mixin.create_page(
                space_key=space_key, title=title, body=storage_body, is_markdown=False
            )

            # Assert
            # Verify conversion was not called
            pages_mixin.preprocessor.markdown_to_confluence_storage.assert_not_called()

            # Verify create_page was called with the original content
            pages_mixin.confluence.create_page.assert_called_once_with(
                space=space_key,
                title=title,
                body=storage_body,
                parent_id=None,
                representation="storage",
            )

    def test_update_page_with_markdown(self, pages_mixin):
        """Test updating a page with markdown content."""
        # Arrange
        page_id = "987654321"
        title = "Updated Page"
        markdown_body = "# Updated Content\n\nThis is *updated* content."
        storage_format = (
            "<h1>Updated Content</h1><p>This is <em>updated</em> content.</p>"
        )

        # Mock the markdown conversion
        pages_mixin.preprocessor.markdown_to_confluence_storage.return_value = (
            storage_format
        )

        # Mock get_page_content
        with patch.object(
            pages_mixin,
            "get_page_content",
            return_value=ConfluencePage(
                id=page_id,
                title=title,
                content="Updated content",
                space={"key": "PROJ", "name": "Project"},
            ),
        ):
            # Act
            result = pages_mixin.update_page(
                page_id=page_id,
                title=title,
                body=markdown_body,
                is_minor_edit=True,
                version_comment="Updated test",
                is_markdown=True,
            )

            # Assert
            # Verify markdown was converted
            pages_mixin.preprocessor.markdown_to_confluence_storage.assert_called_once_with(
                markdown_body, enable_heading_anchors=False, table_layout=None
            )

            # Verify update_page was called with the converted content
            pages_mixin.confluence.update_page.assert_called_once_with(
                page_id=page_id,
                title=title,
                body=storage_format,
                type="page",
                representation="storage",
                minor_edit=True,
                version_comment="Updated test",
                always_update=True,
            )

    def test_update_page_with_parent_id(self, pages_mixin):
        """Test updating a page and changing its parent."""
        # Arrange
        page_id = "987654321"
        title = "Updated Page"
        body = "<p>Updated content</p>"
        parent_id = "123456789"
        is_minor_edit = False
        version_comment = "Parent changed"

        # Mock get_page_content to return a document
        mock_document = ConfluencePage(
            id=page_id,
            title=title,
            content="Updated content",
            space={"key": "PROJ", "name": "Project"},
            version={"number": 2},
        )
        with patch.object(pages_mixin, "get_page_content", return_value=mock_document):
            # Act
            result = pages_mixin.update_page(
                page_id=page_id,
                title=title,
                body=body,
                is_minor_edit=is_minor_edit,
                version_comment=version_comment,
                is_markdown=False,
                parent_id=parent_id,
            )

            # Assert
            pages_mixin.confluence.update_page.assert_called_once_with(
                page_id=page_id,
                title=title,
                body=body,
                type="page",
                representation="storage",
                minor_edit=is_minor_edit,
                version_comment=version_comment,
                always_update=True,
                parent_id=parent_id,
            )
            assert result.id == page_id
            assert result.title == title
            assert result.version.number == 2

    def test_non_oauth_still_uses_v1_api(self, pages_mixin):
        """Test that non-OAuth authentication still uses v1 API."""
        # This test ensures backward compatibility for API token/basic auth
        # Arrange
        space_key = "PROJ"
        title = "New V1 Test Page"
        body = "<p>Test content for V1</p>"

        # Mock get_page_content to return a ConfluencePage
        with patch.object(
            pages_mixin,
            "get_page_content",
            return_value=ConfluencePage(
                id="v1_123456789",
                title=title,
                content="V1 page content",
                space={"key": space_key, "name": "Project"},
            ),
        ):
            # Act
            result = pages_mixin.create_page(space_key, title, body, is_markdown=False)

            # Assert that v1 API was used
            pages_mixin.confluence.create_page.assert_called_once_with(
                space=space_key,
                title=title,
                body=body,
                parent_id=None,
                representation="storage",
            )

            # Verify result is a ConfluencePage
            assert isinstance(result, ConfluencePage)
            assert result.id == "v1_123456789"
            assert result.title == title

    @pytest.mark.parametrize(
        "body",
        [None, {"storage": None}, {"storage": {"value": None}}],
        ids=["body=None", "storage=None", "value=None"],
    )
    def test_get_page_content_missing_body_regression(self, pages_mixin, body):
        """Regression test for #760: handle missing body.storage.value."""
        pages_mixin.confluence.get_page_by_id.return_value = {
            "id": "123456",
            "title": "Test",
            "space": {"key": "TEST"},
            "body": body,
            "version": {"number": 1},
        }
        pages_mixin.config.url = "https://confluence.example.com"
        result = pages_mixin.get_page_content("123456")
        assert isinstance(result, ConfluencePage)
        assert result.id == "123456"

    def test_get_page_by_title_missing_body_regression(self, pages_mixin):
        """Regression test for #760: get_page_by_title handles None body."""
        pages_mixin.confluence.get_page_by_title.return_value = {
            "id": "123456",
            "title": "Test",
            "space": {"key": "TEST"},
            "body": None,
            "version": {"number": 1},
        }
        pages_mixin.config.url = "https://confluence.example.com"
        result = pages_mixin.get_page_by_title("TEST", "Test")
        assert isinstance(result, ConfluencePage)

    def test_get_space_pages_missing_body_regression(self, pages_mixin):
        """Regression test for #760: get_space_pages handles None body."""
        pages_mixin.confluence.get_all_pages_from_space.return_value = [
            {
                "id": "1",
                "title": "A",
                "space": {"key": "T"},
                "body": None,
                "version": {"number": 1},
            },
            {
                "id": "2",
                "title": "B",
                "space": {"key": "T"},
                "body": {"storage": None},
                "version": {"number": 1},
            },
        ]
        pages_mixin.config.url = "https://example.atlassian.net/wiki"
        results = pages_mixin.get_space_pages("T")
        assert len(results) == 2

    def test_get_page_history_success_v1(self, pages_mixin):
        """Test successfully retrieving a historical page version using v1 API with markdown."""
        # Arrange
        page_id = "987654321"
        version = 2
        pages_mixin.config.url = "https://confluence.example.com"

        # Mock the v1 API response for historical page
        historical_page_data = {
            "id": page_id,
            "title": "Historical Meeting Notes",
            "space": {"key": "PROJ", "name": "Project Space"},
            "version": {"number": version},
            "body": {
                "storage": {
                    "value": "<h2>Historical Content</h2><p>This is historical content</p>"
                }
            },
            "children": {"attachment": {"results": []}},
        }
        pages_mixin.confluence.get_page_by_id.return_value = historical_page_data

        # Mock the preprocessor
        pages_mixin.preprocessor.process_html_content.return_value = (
            "<h2>Historical Content</h2><p>This is historical content</p>",
            "## Historical Content\n\nThis is historical content",
        )

        # Mock emoji to return None
        pages_mixin.confluence.get_page_properties.return_value = {"results": []}

        # Act
        result = pages_mixin.get_page_history(
            page_id, version, convert_to_markdown=True
        )

        # Assert - verify v1 API was called with correct parameters
        pages_mixin.confluence.get_page_by_id.assert_called_once_with(
            page_id=page_id,
            status="historical",
            version=version,
            expand="body.storage,version,space,children.attachment,history",
        )

        # Verify result is a ConfluencePage
        assert isinstance(result, ConfluencePage)
        assert result.id == page_id
        assert result.title == "Historical Meeting Notes"
        assert result.version.number == version
        assert result.content == "## Historical Content\n\nThis is historical content"
        assert result.space.key == "PROJ"

    def test_get_page_history_html_v1(self, pages_mixin):
        """Test retrieving historical version with HTML format (convert_to_markdown=False)."""
        # Arrange
        page_id = "987654321"
        version = 3
        pages_mixin.config.url = "https://confluence.example.com"

        historical_page_data = {
            "id": page_id,
            "title": "HTML Historical Page",
            "space": {"key": "PROJ"},
            "version": {"number": version},
            "body": {"storage": {"value": "<p>HTML content</p>"}},
            "children": {"attachment": {"results": []}},
        }
        pages_mixin.confluence.get_page_by_id.return_value = historical_page_data

        pages_mixin.preprocessor.process_html_content.return_value = (
            "<p>Processed HTML content</p>",
            "Processed markdown",
        )
        pages_mixin.confluence.get_page_properties.return_value = {"results": []}

        # Act
        result = pages_mixin.get_page_history(
            page_id, version, convert_to_markdown=False
        )

        # Assert the historical storage is returned unchanged.
        assert isinstance(result, ConfluencePage)
        assert result.content == "<p>HTML content</p>"
        pages_mixin.preprocessor.process_html_content.assert_not_called()
        assert result.version.number == version

    def test_get_page_history_with_attachments_v1(self, pages_mixin):
        """Test that attachments are included in historical version."""
        # Arrange
        page_id = "987654321"
        version = 2
        pages_mixin.config.url = "https://confluence.example.com"

        historical_page_data = {
            "id": page_id,
            "title": "Page with Attachments",
            "space": {"key": "PROJ"},
            "version": {"number": version},
            "body": {"storage": {"value": "<p>Content</p>"}},
            "children": {
                "attachment": {
                    "results": [
                        {
                            "id": "att123",
                            "title": "document.pdf",
                            "extensions": {"mediaType": "application/pdf"},
                        }
                    ]
                }
            },
        }
        pages_mixin.confluence.get_page_by_id.return_value = historical_page_data

        pages_mixin.preprocessor.process_html_content.return_value = (
            "<p>Content</p>",
            "Content",
        )
        pages_mixin.confluence.get_page_properties.return_value = {"results": []}

        # Act
        result = pages_mixin.get_page_history(page_id, version)

        # Assert
        assert isinstance(result, ConfluencePage)
        assert result.attachments is not None
        assert len(result.attachments) == 1
        assert result.attachments[0].id == "att123"
        assert result.attachments[0].title == "document.pdf"

    def test_get_page_history_missing_body_v1(self, pages_mixin):
        """Regression test for #760: handle missing body.storage.value gracefully."""
        # Arrange
        page_id = "987654321"
        version = 1
        pages_mixin.config.url = "https://confluence.example.com"

        # Mock historical page with missing body
        historical_page_data = {
            "id": page_id,
            "title": "Page Without Body",
            "space": {"key": "PROJ"},
            "version": {"number": version},
            "body": None,  # Missing body
            "children": {"attachment": {"results": []}},
        }
        pages_mixin.confluence.get_page_by_id.return_value = historical_page_data

        # Mock preprocessor to return empty strings for missing body
        pages_mixin.preprocessor.process_html_content.return_value = ("", "")
        pages_mixin.confluence.get_page_properties.return_value = {"results": []}

        # Act - should not raise exception
        result = pages_mixin.get_page_history(page_id, version)

        # Assert - empty content should be handled gracefully
        assert isinstance(result, ConfluencePage)
        assert result.id == page_id
        assert result.content == ""

    def test_get_page_history_auth_error_v1(self, pages_mixin):
        """Test that authentication errors raise MCPAtlassianAuthenticationError."""
        # Arrange
        page_id = "987654321"
        version = 1

        from requests.exceptions import HTTPError

        from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError

        # Create a mock HTTP error response with 401
        mock_response = MagicMock()
        mock_response.status_code = 401
        http_error = HTTPError()
        http_error.response = mock_response

        pages_mixin.confluence.get_page_by_id.side_effect = http_error

        # Act/Assert
        with pytest.raises(
            MCPAtlassianAuthenticationError,
            match="Authentication failed for Confluence API",
        ):
            pages_mixin.get_page_history(page_id, version)

    def test_get_page_history_http_error_v1(self, pages_mixin):
        """Test that non-auth HTTP errors are propagated."""
        # Arrange
        page_id = "987654321"
        version = 1

        from requests.exceptions import HTTPError

        # Create a mock HTTP error response with 500
        mock_response = MagicMock()
        mock_response.status_code = 500
        http_error = HTTPError("Internal Server Error")
        http_error.response = mock_response

        pages_mixin.confluence.get_page_by_id.side_effect = http_error

        # Act/Assert - should propagate the HTTPError
        with pytest.raises(HTTPError, match="Internal Server Error"):
            pages_mixin.get_page_history(page_id, version)

    def test_get_page_history_includes_emoji_v1(self, pages_mixin):
        """Test that emoji is fetched and included in historical version result."""
        # Arrange
        page_id = "987654321"
        version = 1
        pages_mixin.config.url = "https://confluence.example.com"

        historical_page_data = {
            "id": page_id,
            "title": "Page with Emoji",
            "space": {"key": "PROJ"},
            "version": {"number": version},
            "body": {"storage": {"value": "<p>Content with emoji</p>"}},
            "children": {"attachment": {"results": []}},
        }
        pages_mixin.confluence.get_page_by_id.return_value = historical_page_data

        # Mock preprocessor
        pages_mixin.preprocessor.process_html_content.return_value = (
            "<p>Content with emoji</p>",
            "Content with emoji",
        )

        # Mock emoji properties
        pages_mixin.confluence.get_page_properties.return_value = {
            "results": [
                {
                    "key": "emoji-title-published",
                    "value": {"fallback": "📖"},
                },
            ]
        }

        # Act
        result = pages_mixin.get_page_history(page_id, version)

        # Assert - emoji should be included
        assert isinstance(result, ConfluencePage)
        assert result.emoji == "📖"
        assert result.version.number == version


class TestPagesOAuthMixin:
    """Tests for PagesMixin with OAuth authentication."""

    @pytest.fixture
    def oauth_pages_mixin(self, oauth_confluence_client):
        """Create a PagesMixin instance for OAuth testing."""
        # PagesMixin inherits from ConfluenceClient, so we need to create it properly
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = PagesMixin()
            # Copy the necessary attributes from our mocked client
            mixin.confluence = oauth_confluence_client.confluence
            mixin.config = oauth_confluence_client.config
            mixin.preprocessor = oauth_confluence_client.preprocessor
            return mixin

    def test_create_page_oauth_uses_v2_api(self, oauth_pages_mixin):
        """Test that OAuth authentication uses v2 API for creating pages."""
        # Arrange
        space_key = "PROJ"
        title = "New OAuth Test Page"
        body = "<p>Test content for OAuth</p>"
        parent_id = "987654321"

        # Mock the v2 adapter
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.create_page.return_value = {
                "id": "oauth_123456789",
                "title": title,
            }

            # Mock get_page_content to return a ConfluencePage
            with patch.object(
                oauth_pages_mixin,
                "get_page_content",
                return_value=ConfluencePage(
                    id="oauth_123456789",
                    title=title,
                    content="OAuth page content",
                    space={"key": space_key, "name": "Project"},
                ),
            ):
                # Act - specify is_markdown=False since we're directly providing storage format
                result = oauth_pages_mixin.create_page(
                    space_key, title, body, parent_id, is_markdown=False
                )

                # Assert that v2 API was used instead of v1
                mock_v2_adapter.create_page.assert_called_once_with(
                    space_key=space_key,
                    title=title,
                    body=body,
                    parent_id=parent_id,
                    representation="storage",
                )

                # Verify v1 API was NOT called
                oauth_pages_mixin.confluence.create_page.assert_not_called()

                # Verify result is a ConfluencePage
                assert isinstance(result, ConfluencePage)
                assert result.id == "oauth_123456789"

    def test_create_page_oauth_with_wiki_format(self, oauth_pages_mixin):
        """Test that OAuth authentication uses v2 API for creating pages with wiki format."""
        # Arrange
        space_key = "PROJ"
        title = "OAuth Wiki Test Page"
        wiki_body = "h1. OAuth Wiki Test\n\n* Item 1\n* Item 2"

        # Mock the v2 adapter
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.create_page.return_value = {
                "id": "oauth_wiki_123",
                "title": title,
            }

            # Mock get_page_content to return a ConfluencePage
            with patch.object(
                oauth_pages_mixin,
                "get_page_content",
                return_value=ConfluencePage(
                    id="oauth_wiki_123",
                    title=title,
                    content="OAuth wiki page content",
                    space={"key": space_key, "name": "Project"},
                ),
            ):
                # Act - use wiki format
                result = oauth_pages_mixin.create_page(
                    space_key,
                    title,
                    wiki_body,
                    is_markdown=False,
                    content_representation="wiki",
                )

                # Assert that v2 API was used with wiki representation
                mock_v2_adapter.create_page.assert_called_once_with(
                    space_key=space_key,
                    title=title,
                    body=wiki_body,
                    parent_id=None,
                    representation="wiki",
                )

                # Verify v1 API was NOT called
                oauth_pages_mixin.confluence.create_page.assert_not_called()

                # Verify no markdown conversion happened
                oauth_pages_mixin.preprocessor.markdown_to_confluence_storage.assert_not_called()

                # Verify result is a ConfluencePage
                assert isinstance(result, ConfluencePage)
                assert result.id == "oauth_wiki_123"
                assert result.title == title

    @staticmethod
    def _read_back_error(status_code):
        """Build the error get_page_content raises for a failed v2 read."""
        response = MagicMock()
        response.status_code = status_code
        try:
            try:
                try:
                    raise HTTPError(f"{status_code} Client Error", response=response)
                except HTTPError as e:
                    raise ValueError(f"Failed to get page '555': {e}") from e
            except ValueError as e:
                raise Exception(f"Error retrieving page content: {e}") from e
        except Exception as e:  # noqa: BLE001
            return e

    @staticmethod
    def _v1_read_back_error(status_code):
        """Build the error get_page_content raises for a failed v1 read.

        atlassian-python-api raises ApiError inside its ``except HTTPError``
        block without ``from``, so the HTTP error is the context, not the cause.
        """
        response = MagicMock()
        response.status_code = status_code
        try:
            try:
                try:
                    raise HTTPError("Not Found", response=response)
                except HTTPError as e:
                    raise ApiError("There is no content with the given id", reason=e)
            except ApiError as e:
                raise Exception(f"Error retrieving page content: {e}") from e
        except Exception as e:  # noqa: BLE001
            return e

    def _create_with_read_back(self, mixin, read_back):
        with (
            patch(
                "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
            ) as adapter_class,
            patch("time.sleep"),
            patch.object(mixin, "get_page_content", side_effect=read_back) as read,
        ):
            adapter_class.return_value.create_page.return_value = {"id": "555"}
            try:
                return mixin.create_page(
                    "PROJ", "T", "<p>x</p>", is_markdown=False
                ), read
            except Exception as e:  # noqa: BLE001
                return e, read

    def test_create_page_read_back_retries_a_404(self, oauth_pages_mixin):
        page = ConfluencePage(id="555", title="T", content="x")
        result, read = self._create_with_read_back(
            oauth_pages_mixin, [self._read_back_error(404), page]
        )
        assert result is page
        assert read.call_count == 2

    def test_create_page_read_back_retries_a_v1_404(self, oauth_pages_mixin):
        page = ConfluencePage(id="555", title="T", content="x")
        result, read = self._create_with_read_back(
            oauth_pages_mixin, [self._v1_read_back_error(404), page]
        )
        assert result is page
        assert read.call_count == 2

    def test_create_page_read_back_failure_says_page_was_created(
        self, oauth_pages_mixin
    ):
        result, read = self._create_with_read_back(
            oauth_pages_mixin, self._read_back_error(404)
        )
        assert isinstance(result, Exception)
        assert "was created" in str(result)
        assert "555" in str(result)
        assert 1 < read.call_count <= 5

    def test_create_page_read_back_does_not_retry_other_errors(self, oauth_pages_mixin):
        result, read = self._create_with_read_back(
            oauth_pages_mixin, [self._read_back_error(500)]
        )
        assert isinstance(result, Exception)
        assert read.call_count == 1

    def test_update_page_oauth_uses_v2_api(self, oauth_pages_mixin):
        """Test that OAuth authentication uses v2 API for updating pages."""
        # Arrange
        page_id = "oauth_987654321"
        title = "Updated OAuth Test Page"
        body = "<p>Updated test content for OAuth</p>"
        version_comment = "OAuth update test"

        # Mock the v2 adapter
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.update_page.return_value = {
                "id": page_id,
                "title": title,
            }

            # Mock get_page_content to return a ConfluencePage
            with patch.object(
                oauth_pages_mixin,
                "get_page_content",
                return_value=ConfluencePage(
                    id=page_id,
                    title=title,
                    content="Updated OAuth page content",
                    version={"number": 2},
                ),
            ):
                # Act - specify is_markdown=False since we're directly providing storage format
                result = oauth_pages_mixin.update_page(
                    page_id,
                    title,
                    body,
                    is_markdown=False,
                    version_comment=version_comment,
                )

                # Assert that v2 API was used instead of v1
                mock_v2_adapter.update_page.assert_called_once_with(
                    page_id=page_id,
                    title=title,
                    body=body,
                    representation="storage",
                    version_comment=version_comment,
                )

                # Verify v1 API was NOT called
                oauth_pages_mixin.confluence.update_page.assert_not_called()

                # Verify result is a ConfluencePage
                assert isinstance(result, ConfluencePage)
                assert result.id == page_id
                assert result.title == title

    def test_get_page_content_oauth_uses_v2_api(self, oauth_pages_mixin):
        """Test that OAuth authentication uses v2 API for getting page content."""
        # Arrange
        page_id = "oauth_get_123"

        # Mock the v2 adapter
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter

            # Mock v2 API response
            mock_v2_adapter.get_page.return_value = {
                "id": page_id,
                "title": "OAuth Test Page",
                "body": {"storage": {"value": "<p>OAuth page content</p>"}},
                "space": {"key": "PROJ", "name": "Project"},
                "version": {"number": 3},
            }

            # Mock get_page_emoji
            mock_v2_adapter.get_page_emoji.return_value = None

            # Mock the preprocessor
            oauth_pages_mixin.preprocessor.process_html_content.return_value = (
                "<p>Processed HTML</p>",
                "Processed OAuth content",
            )

            # Act
            result = oauth_pages_mixin.get_page_content(
                page_id, convert_to_markdown=True
            )

            # Assert that v2 API was used instead of v1
            mock_v2_adapter.get_page.assert_called_once_with(
                page_id=page_id,
                expand="body.storage,version,space,children.attachment,history",
            )

            # Verify v1 API was NOT called
            oauth_pages_mixin.confluence.get_page_by_id.assert_not_called()

            # Verify the preprocessor was called
            oauth_pages_mixin.preprocessor.process_html_content.assert_called_once_with(
                "<p>OAuth page content</p>",
                space_key="PROJ",
                confluence_client=oauth_pages_mixin.confluence,
                content_id=page_id,
                attachments=[],
            )

            # Verify result is a ConfluencePage with correct data
            assert isinstance(result, ConfluencePage)
            assert result.id == page_id
            assert result.title == "OAuth Test Page"
            assert result.content == "Processed OAuth content"
            assert result.space.key == "PROJ"
            assert result.version.number == 3

    def test_delete_page_oauth_uses_v2_api(self, oauth_pages_mixin):
        """Test that OAuth authentication uses v2 API for deleting pages."""
        # Arrange
        page_id = "oauth_delete_123"

        # Mock the v2 adapter
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.delete_page.return_value = True

            # Act
            result = oauth_pages_mixin.delete_page(page_id)

            # Assert that v2 API was used instead of v1
            mock_v2_adapter.delete_page.assert_called_once_with(page_id=page_id)

            # Verify v1 API was NOT called
            oauth_pages_mixin.confluence.remove_page.assert_not_called()

            # Verify result
            assert result is True

    def test_get_page_history_oauth_uses_v2_api(self, oauth_pages_mixin):
        """Test that OAuth authentication uses v2 API for getting page history."""
        # Arrange
        page_id = "oauth_history_123"
        version = 2

        # Mock the v2 adapter
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter

            # Mock v2 API response for historical page
            mock_v2_adapter.get_page_by_version.return_value = {
                "id": page_id,
                "title": "OAuth Historical Page",
                "space": {"key": "OAUTH", "name": "OAuth Space"},
                "version": {"number": version},
                "body": {
                    "storage": {"value": "<h2>OAuth Historical</h2><p>Content</p>"}
                },
                "children": {"attachment": {"results": []}},
            }

            # Mock emoji
            mock_v2_adapter.get_page_emoji.return_value = None

            # Mock preprocessor
            oauth_pages_mixin.preprocessor.process_html_content.return_value = (
                "<h2>OAuth Historical</h2><p>Content</p>",
                "## OAuth Historical\n\nContent",
            )

            # Act
            result = oauth_pages_mixin.get_page_history(
                page_id, version, convert_to_markdown=True
            )

            # Assert that v2 API was used instead of v1
            mock_v2_adapter.get_page_by_version.assert_called_once_with(
                page_id=page_id,
                version=version,
                expand="body.storage,version,space,children.attachment,history",
            )

            # Verify v1 API was NOT called
            oauth_pages_mixin.confluence.get_page_by_id.assert_not_called()

            # Verify result
            assert isinstance(result, ConfluencePage)
            assert result.id == page_id
            assert result.title == "OAuth Historical Page"
            assert result.version.number == version
            assert result.content == "## OAuth Historical\n\nContent"
            assert result.space.key == "OAUTH"

    def test_get_page_history_oauth_success(self, oauth_pages_mixin):
        """Test successfully retrieving historical version with OAuth."""
        # Arrange
        page_id = "oauth_hist_456"
        version = 3

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter

            mock_v2_adapter.get_page_by_version.return_value = {
                "id": page_id,
                "title": "OAuth Page Version 3",
                "space": {"key": "PROJ", "name": "Project"},
                "version": {"number": version},
                "body": {"storage": {"value": "<p>Version 3 content</p>"}},
                "children": {"attachment": {"results": []}},
            }

            mock_v2_adapter.get_page_emoji.return_value = None
            oauth_pages_mixin.preprocessor.process_html_content.return_value = (
                "<p>Version 3 content</p>",
                "Version 3 content",
            )

            # Act
            result = oauth_pages_mixin.get_page_history(page_id, version)

            # Assert
            assert isinstance(result, ConfluencePage)
            assert result.id == page_id
            assert result.version.number == version
            assert result.content == "Version 3 content"
            assert result.space.key == "PROJ"

    def test_get_page_history_oauth_html(self, oauth_pages_mixin):
        """Test retrieving historical version with HTML format using OAuth."""
        # Arrange
        page_id = "oauth_html_789"
        version = 1

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter

            mock_v2_adapter.get_page_by_version.return_value = {
                "id": page_id,
                "title": "OAuth HTML Version",
                "space": {"key": "PROJ"},
                "version": {"number": version},
                "body": {"storage": {"value": "<h1>HTML</h1>"}},
                "children": {"attachment": {"results": []}},
            }

            mock_v2_adapter.get_page_emoji.return_value = None
            oauth_pages_mixin.preprocessor.process_html_content.return_value = (
                "<h1>Processed HTML</h1>",
                "Processed markdown",
            )

            # Act - get HTML instead of markdown
            result = oauth_pages_mixin.get_page_history(
                page_id, version, convert_to_markdown=False
            )

            # Assert the historical storage is returned unchanged.
            assert isinstance(result, ConfluencePage)
            assert result.content == "<h1>HTML</h1>"
            oauth_pages_mixin.preprocessor.process_html_content.assert_not_called()
            assert result.version.number == version

    def test_get_page_history_oauth_missing_body(self, oauth_pages_mixin):
        """Test handling missing body with v2 API."""
        # Arrange
        page_id = "oauth_no_body_123"
        version = 1

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter

            # Mock historical page with missing body
            mock_v2_adapter.get_page_by_version.return_value = {
                "id": page_id,
                "title": "OAuth No Body",
                "space": {"key": "PROJ"},
                "version": {"number": version},
                "body": None,
                "children": {"attachment": {"results": []}},
            }

            mock_v2_adapter.get_page_emoji.return_value = None
            # Mock preprocessor to return empty strings for missing body
            oauth_pages_mixin.preprocessor.process_html_content.return_value = ("", "")

            # Act - should not raise exception
            result = oauth_pages_mixin.get_page_history(page_id, version)

            # Assert - empty content should be handled gracefully
            assert isinstance(result, ConfluencePage)
            assert result.id == page_id
            assert result.content == ""

    def test_get_page_history_includes_emoji_oauth(self, oauth_pages_mixin):
        """Test that emoji is fetched and included in historical version with OAuth."""
        # Arrange
        page_id = "oauth_emoji_hist_123"
        version = 2

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter

            mock_v2_adapter.get_page_by_version.return_value = {
                "id": page_id,
                "title": "OAuth Emoji History",
                "space": {"key": "PROJ", "name": "Project"},
                "version": {"number": version},
                "body": {"storage": {"value": "<p>Content</p>"}},
                "children": {"attachment": {"results": []}},
            }

            # Mock emoji
            mock_v2_adapter.get_page_emoji.return_value = "🔥"

            oauth_pages_mixin.preprocessor.process_html_content.return_value = (
                "<p>Content</p>",
                "Content",
            )

            # Act
            result = oauth_pages_mixin.get_page_history(page_id, version)

            # Assert - emoji should be included
            assert isinstance(result, ConfluencePage)
            assert result.emoji == "🔥"
            assert result.version.number == version


class TestPageEmoji:
    """Tests for page title emoji functionality."""

    @pytest.fixture
    def pages_mixin(self, confluence_client):
        """Create a PagesMixin instance for testing."""
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = PagesMixin()
            mixin.confluence = confluence_client.confluence
            mixin.config = confluence_client.config
            mixin.preprocessor = confluence_client.preprocessor
            mixin.config.url = "https://confluence.example.com"
            mixin.config.auth_type = "pat"
            mixin.config.personal_token = "test_pat"
            return mixin

    def test_extract_emoji_from_property_with_fallback(self, pages_mixin):
        """Test extracting emoji from property with fallback attribute."""
        value = {"id": "1f4dd", "shortName": ":memo:", "fallback": "📝"}
        result = extract_emoji_from_property(value)
        assert result == "📝"

    def test_extract_emoji_from_property_with_shortname(self, pages_mixin):
        """Test extracting emoji from property with shortName when no fallback."""
        value = {"id": "1f4dd", "shortName": ":memo:"}
        result = extract_emoji_from_property(value)
        assert result == ":memo:"

    def test_extract_emoji_from_property_with_id(self, pages_mixin):
        """Test extracting emoji from property using hex id conversion."""
        value = {"id": "1f4dd"}  # Memo emoji code point
        result = extract_emoji_from_property(value)
        assert result == "📝"

    def test_extract_emoji_from_property_string(self, pages_mixin):
        """Test extracting emoji from string property value."""
        result = extract_emoji_from_property("🚀")
        assert result == "🚀"

    def test_extract_emoji_from_property_none(self, pages_mixin):
        """Test extracting emoji from None value."""
        result = extract_emoji_from_property(None)
        assert result is None

    def test_extract_emoji_from_property_empty_dict(self, pages_mixin):
        """Test extracting emoji from empty dict."""
        result = extract_emoji_from_property({})
        assert result is None

    def test_get_page_emoji_v1_api(self, pages_mixin):
        """Test getting page emoji via v1 API (non-OAuth)."""
        # Mock the properties API response
        pages_mixin.confluence.get_page_properties.return_value = {
            "results": [
                {
                    "key": "emoji-title-published",
                    "value": {"id": "1f680", "shortName": ":rocket:", "fallback": "🚀"},
                },
            ]
        }

        result = pages_mixin._get_page_emoji("123456")
        assert result == "🚀"
        pages_mixin.confluence.get_page_properties.assert_called_once_with("123456")

    def test_get_page_emoji_supports_v5_property_list(self, pages_mixin):
        """Read page properties when the client returns the v5 list shape."""
        pages_mixin.confluence.get_page_properties.return_value = [
            {
                "key": "emoji-title-published",
                "value": {"fallback": "🚀"},
            }
        ]

        assert pages_mixin._get_page_emoji("123456") == "🚀"

    def test_get_page_emoji_draft_fallback(self, pages_mixin):
        """Test getting page emoji from draft when published not available."""
        pages_mixin.confluence.get_page_properties.return_value = {
            "results": [
                {
                    "key": "emoji-title-draft",
                    "value": {"fallback": "📋"},
                },
            ]
        }

        result = pages_mixin._get_page_emoji("123456")
        assert result == "📋"

    def test_get_page_emoji_no_emoji(self, pages_mixin):
        """Test getting page emoji when none is set."""
        pages_mixin.confluence.get_page_properties.return_value = {
            "results": [
                {"key": "some-other-property", "value": "something"},
            ]
        }

        result = pages_mixin._get_page_emoji("123456")
        assert result is None

    def test_get_page_emoji_empty_properties(self, pages_mixin):
        """Test getting page emoji with empty properties."""
        pages_mixin.confluence.get_page_properties.return_value = {"results": []}

        result = pages_mixin._get_page_emoji("123456")
        assert result is None

    def test_get_page_emoji_api_error(self, pages_mixin):
        """Test that API errors return None gracefully."""
        pages_mixin.confluence.get_page_properties.side_effect = Exception("API Error")

        result = pages_mixin._get_page_emoji("123456")
        assert result is None

    def test_get_page_content_includes_emoji(self, pages_mixin):
        """Test that get_page_content includes emoji in result."""
        page_id = "987654321"
        pages_mixin.config.url = "https://confluence.example.com"

        # Mock the emoji properties
        pages_mixin.confluence.get_page_properties.return_value = {
            "results": [
                {
                    "key": "emoji-title-published",
                    "value": {"fallback": "📖"},
                },
            ]
        }

        result = pages_mixin.get_page_content(page_id, convert_to_markdown=True)

        assert isinstance(result, ConfluencePage)
        assert result.emoji == "📖"

    def test_get_page_by_title_includes_emoji(self, pages_mixin):
        """Test that get_page_by_title includes emoji in result."""
        space_key = "DEMO"
        title = "Example Page"

        pages_mixin.confluence.get_page_by_title.return_value = {
            "id": "987654321",
            "title": title,
            "space": {"key": space_key},
            "body": {"storage": {"value": "<p>Example content</p>"}},
            "version": {"number": 1},
        }

        pages_mixin.preprocessor.process_html_content.return_value = (
            "<p>Processed HTML</p>",
            "Processed Markdown",
        )

        # Mock the emoji properties
        pages_mixin.confluence.get_page_properties.return_value = {
            "results": [
                {
                    "key": "emoji-title-published",
                    "value": {"fallback": "✨"},
                },
            ]
        }

        result = pages_mixin.get_page_by_title(space_key, title)

        assert result is not None
        assert result.emoji == "✨"

    def test_set_page_emoji_success(self, pages_mixin):
        """Test successfully setting a page emoji."""
        page_id = "set_emoji_123"

        # Mock set_page_property for creating new property
        pages_mixin.confluence.get_page_properties.return_value = {"results": []}
        pages_mixin.confluence.set_page_property.return_value = {
            "key": "emoji-title-published"
        }

        result = pages_mixin._set_page_emoji(page_id, "🚀")

        assert result is True
        # Emoji 🚀 has Unicode code point U+1F680 - Confluence expects just the hex string
        # Both published and draft properties should be set
        assert pages_mixin.confluence.set_page_property.call_count == 2
        pages_mixin.confluence.set_page_property.assert_any_call(
            page_id,
            {"key": "emoji-title-published", "value": "1f680"},
        )
        pages_mixin.confluence.set_page_property.assert_any_call(
            page_id,
            {"key": "emoji-title-draft", "value": "1f680"},
        )

    def test_set_page_emoji_update_existing(self, pages_mixin):
        """Test updating an existing page emoji."""
        page_id = "update_emoji_123"

        # The v1 API doesn't need to fetch existing properties - it just sets the value
        pages_mixin.confluence.set_page_property.return_value = {
            "key": "emoji-title-published"
        }

        result = pages_mixin._set_page_emoji(page_id, "🎉")

        assert result is True
        # Emoji 🎉 has Unicode code point U+1F389 - Confluence expects just the hex string
        # Both published and draft properties should be set
        assert pages_mixin.confluence.set_page_property.call_count == 2
        pages_mixin.confluence.set_page_property.assert_any_call(
            page_id,
            {"key": "emoji-title-published", "value": "1f389"},
        )
        pages_mixin.confluence.set_page_property.assert_any_call(
            page_id,
            {"key": "emoji-title-draft", "value": "1f389"},
        )

    def test_set_page_emoji_remove(self, pages_mixin):
        """Test removing a page emoji by setting to None."""
        page_id = "remove_emoji_123"

        # Mock existing emoji property
        pages_mixin.confluence.get_page_properties.return_value = {
            "results": [
                {
                    "key": "emoji-title-published",
                    "value": {"fallback": "📝"},
                    "version": {"number": 1},
                }
            ]
        }
        pages_mixin.confluence.delete_page_property.return_value = True

        result = pages_mixin._set_page_emoji(page_id, None)

        assert result is True
        # Both published and draft properties should be deleted
        assert pages_mixin.confluence.delete_page_property.call_count == 2
        pages_mixin.confluence.delete_page_property.assert_any_call(
            page_id, "emoji-title-published"
        )
        pages_mixin.confluence.delete_page_property.assert_any_call(
            page_id, "emoji-title-draft"
        )

    def test_set_page_emoji_remove_nonexistent(self, pages_mixin):
        """Test removing emoji when none exists still succeeds."""
        page_id = "no_emoji_123"

        # The Atlassian client wraps a 404 from delete_page_property in ApiError.
        response = MagicMock()
        response.status_code = 404
        pages_mixin.confluence.delete_page_property.side_effect = ApiError(
            "There is no content with the given id or permission to view it",
            reason=HTTPError("404 Not Found", response=response),
        )

        result = pages_mixin._set_page_emoji(page_id, None)

        # Should succeed even if property doesn't exist (exception caught)
        assert result is True
        # Both published and draft properties should be attempted to delete
        assert pages_mixin.confluence.delete_page_property.call_count == 2
        pages_mixin.confluence.delete_page_property.assert_any_call(
            page_id, "emoji-title-published"
        )
        pages_mixin.confluence.delete_page_property.assert_any_call(
            page_id, "emoji-title-draft"
        )

    def test_set_page_emoji_remove_reports_failure_on_denied_delete(self, pages_mixin):
        """A delete rejected by the API must not be reported as a removal."""
        page_id = "denied_emoji_123"

        response = MagicMock()
        response.status_code = 403
        pages_mixin.confluence.delete_page_property.side_effect = HTTPError(
            "403 Forbidden", response=response
        )

        result = pages_mixin._set_page_emoji(page_id, None)

        assert result is False

    def test_set_page_emoji_remove_reports_failure_on_transport_error(
        self, pages_mixin
    ):
        """A dropped connection must not be reported as a removal."""
        page_id = "dropped_emoji_123"

        pages_mixin.confluence.delete_page_property.side_effect = ConnectionError(
            "connection reset"
        )

        result = pages_mixin._set_page_emoji(page_id, None)

        assert result is False

    def test_set_page_emoji_failure(self, pages_mixin):
        """Test handling failure when setting emoji."""
        page_id = "fail_emoji_123"

        pages_mixin.confluence.get_page_properties.return_value = {"results": []}
        pages_mixin.confluence.set_page_property.side_effect = Exception("API error")

        result = pages_mixin._set_page_emoji(page_id, "💥")

        assert result is False


class TestPageEmojiOAuth:
    """Tests for page emoji with OAuth authentication."""

    @pytest.fixture
    def oauth_pages_mixin(self, oauth_confluence_client):
        """Create a PagesMixin instance for OAuth testing."""
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = PagesMixin()
            mixin.confluence = oauth_confluence_client.confluence
            mixin.config = oauth_confluence_client.config
            mixin.preprocessor = oauth_confluence_client.preprocessor
            return mixin

    def test_get_page_emoji_oauth_uses_v2_api(self, oauth_pages_mixin):
        """Test that OAuth authentication uses v2 API for getting page emoji."""
        page_id = "oauth_emoji_123"

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.get_page_emoji.return_value = "🎉"

            result = oauth_pages_mixin._get_page_emoji(page_id)

            mock_v2_adapter.get_page_emoji.assert_called_once_with(page_id)
            assert result == "🎉"

    def test_get_page_content_oauth_includes_emoji(self, oauth_pages_mixin):
        """Test that OAuth get_page_content includes emoji in result."""
        page_id = "oauth_get_123"

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter

            mock_v2_adapter.get_page.return_value = {
                "id": page_id,
                "title": "OAuth Test Page",
                "body": {"storage": {"value": "<p>OAuth page content</p>"}},
                "space": {"key": "PROJ", "name": "Project"},
                "version": {"number": 3},
            }
            mock_v2_adapter.get_page_emoji.return_value = "🔥"

            oauth_pages_mixin.preprocessor.process_html_content.return_value = (
                "<p>Processed HTML</p>",
                "Processed OAuth content",
            )

            result = oauth_pages_mixin.get_page_content(
                page_id, convert_to_markdown=True
            )

            assert isinstance(result, ConfluencePage)
            assert result.emoji == "🔥"

    def test_set_page_emoji_oauth_uses_v2_api(self, oauth_pages_mixin):
        """Test that OAuth authentication uses v2 API for setting page emoji."""
        page_id = "oauth_set_emoji_123"

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.set_page_emoji.return_value = True

            result = oauth_pages_mixin._set_page_emoji(page_id, "🚀")

            mock_v2_adapter.set_page_emoji.assert_called_once_with(page_id, "🚀")
            assert result is True

    def test_set_page_emoji_oauth_remove(self, oauth_pages_mixin):
        """Test that OAuth can remove emoji by setting to None."""
        page_id = "oauth_remove_emoji_123"

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.set_page_emoji.return_value = True

            result = oauth_pages_mixin._set_page_emoji(page_id, None)

            mock_v2_adapter.set_page_emoji.assert_called_once_with(page_id, None)
            assert result is True


class TestMovePage:
    """Tests for the move_page method."""

    @pytest.fixture
    def pages_mixin(self, confluence_client):
        """Create a PagesMixin instance for testing."""
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = PagesMixin()
            mixin.confluence = confluence_client.confluence
            mixin.config = confluence_client.config
            mixin.preprocessor = confluence_client.preprocessor
            return mixin

    @staticmethod
    def _serve_pages(pages_mixin, pages):
        """Answer get_page_by_id from a {page_id: page_dict} map."""
        pages_mixin.confluence.get_page_by_id.side_effect = lambda page_id, **kwargs: (
            pages[str(page_id)]
        )

    def test_move_page_to_new_parent_same_space(self, pages_mixin):
        """Test moving a page to a new parent within the same space."""
        page_id = "111"
        target_parent_id = "222"

        self._serve_pages(
            pages_mixin,
            {
                target_parent_id: {
                    "id": target_parent_id,
                    "title": "Target Parent",
                    "space": {"key": "PROJ", "name": "Project"},
                },
                page_id: {
                    "id": page_id,
                    "space": {"key": "PROJ"},
                    "ancestors": [{"id": "100"}, {"id": target_parent_id}],
                },
            },
        )

        # Mock move_page
        pages_mixin.confluence.move_page.return_value = {"status": "ok"}

        # Mock get_page_content for the re-fetch after move
        mock_moved_page = ConfluencePage(
            id=page_id,
            title="Moved Page",
            content="Moved content",
            space={"key": "PROJ", "name": "Project"},
            version={"number": 2},
        )
        with patch.object(
            pages_mixin, "get_page_content", return_value=mock_moved_page
        ):
            result = pages_mixin.move_page(
                page_id=page_id, target_parent_id=target_parent_id
            )

        # Verify move_page was called with the correct space_key from the target
        pages_mixin.confluence.move_page.assert_called_once_with(
            "PROJ", page_id, target_id=target_parent_id, position="append"
        )
        assert isinstance(result, ConfluencePage)
        assert result.id == page_id

    def test_move_page_to_different_space_root(self, pages_mixin):
        """Test moving a page to the root of a different space."""
        page_id = "111"
        target_space_key = "NEWSPACE"

        # Mock move_page
        pages_mixin.confluence.move_page.return_value = {"status": "ok"}
        self._serve_pages(
            pages_mixin,
            {page_id: {"id": page_id, "space": {"key": target_space_key}}},
        )

        # Mock get_page_content for the re-fetch after move
        mock_moved_page = ConfluencePage(
            id=page_id,
            title="Moved Page",
            content="Moved content",
            space={"key": target_space_key, "name": "New Space"},
            version={"number": 2},
        )
        with patch.object(
            pages_mixin, "get_page_content", return_value=mock_moved_page
        ):
            result = pages_mixin.move_page(
                page_id=page_id, target_space_key=target_space_key
            )

        # Verify move_page was called with target_space_key and no target_id
        pages_mixin.confluence.move_page.assert_called_once_with(
            target_space_key, page_id, target_id=None, position="append"
        )
        assert isinstance(result, ConfluencePage)
        assert result.space.key == target_space_key

    def test_move_page_with_both_parent_and_space(self, pages_mixin):
        """Test moving a page with both target_parent_id and target_space_key."""
        page_id = "111"
        target_parent_id = "333"
        target_space_key = "OTHERSPACE"

        # Mock move_page
        pages_mixin.confluence.move_page.return_value = {"status": "ok"}
        self._serve_pages(
            pages_mixin,
            {
                page_id: {
                    "id": page_id,
                    "space": {"key": target_space_key},
                    "ancestors": [{"id": target_parent_id}],
                }
            },
        )

        # Mock get_page_content for the re-fetch after move
        mock_moved_page = ConfluencePage(
            id=page_id,
            title="Cross-Space Moved",
            content="Moved content",
            space={"key": target_space_key, "name": "Other Space"},
            version={"number": 2},
        )
        with patch.object(
            pages_mixin, "get_page_content", return_value=mock_moved_page
        ):
            result = pages_mixin.move_page(
                page_id=page_id,
                target_parent_id=target_parent_id,
                target_space_key=target_space_key,
            )

        # When both are given, use target_space_key directly (no need to look up)
        pages_mixin.confluence.move_page.assert_called_once_with(
            target_space_key, page_id, target_id=target_parent_id, position="append"
        )
        assert isinstance(result, ConfluencePage)
        assert result.space.key == target_space_key

    def test_move_page_validation_error_neither_provided(self, pages_mixin):
        """Test that ValueError is raised when neither target is provided."""
        with pytest.raises(ValueError, match="At least one of"):
            pages_mixin.move_page(page_id="111")

    def test_move_page_with_above_position(self, pages_mixin):
        """Test moving a page with 'above' position (sibling ordering)."""
        page_id = "111"
        target_parent_id = "222"

        self._serve_pages(
            pages_mixin,
            {
                target_parent_id: {
                    "id": target_parent_id,
                    "title": "Target Sibling",
                    "space": {"key": "PROJ", "name": "Project"},
                    "ancestors": [{"id": "200"}],
                },
                page_id: {
                    "id": page_id,
                    "space": {"key": "PROJ"},
                    "ancestors": [{"id": "200"}],
                },
            },
        )
        pages_mixin.confluence.move_page.return_value = {"status": "ok"}

        mock_moved_page = ConfluencePage(
            id=page_id,
            title="Moved Above Page",
            content="Content",
            space={"key": "PROJ", "name": "Project"},
            version={"number": 2},
        )
        with patch.object(
            pages_mixin, "get_page_content", return_value=mock_moved_page
        ):
            result = pages_mixin.move_page(
                page_id=page_id,
                target_parent_id=target_parent_id,
                position="above",
            )

        pages_mixin.confluence.move_page.assert_called_once_with(
            "PROJ", page_id, target_id=target_parent_id, position="above"
        )
        assert isinstance(result, ConfluencePage)

    def test_move_page_refused_cross_space_move_raises(self, pages_mixin):
        """movepage.action can answer 2xx while refusing the move."""
        page_id = "111"
        pages_mixin.confluence.move_page.return_value = None
        self._serve_pages(
            pages_mixin,
            {
                page_id: {
                    "id": page_id,
                    "space": {"key": "OLDSPACE"},
                    "ancestors": [{"id": "100"}],
                }
            },
        )

        with pytest.raises(ValueError, match="did not move page 111") as excinfo:
            pages_mixin.move_page(
                page_id=page_id,
                target_parent_id="333",
                target_space_key="NEWSPACE",
            )

        assert "space is 'OLDSPACE', expected 'NEWSPACE'" in str(excinfo.value)
        assert "parent is '100', expected '333'" in str(excinfo.value)

    def test_move_page_refused_parent_change_raises(self, pages_mixin):
        """A same-space move whose parent did not change is reported as failed."""
        page_id = "111"
        target_parent_id = "222"
        pages_mixin.confluence.move_page.return_value = None
        self._serve_pages(
            pages_mixin,
            {
                target_parent_id: {"id": target_parent_id, "space": {"key": "PROJ"}},
                page_id: {
                    "id": page_id,
                    "space": {"key": "PROJ"},
                    "ancestors": [{"id": "100"}],
                },
            },
        )

        with (
            patch.object(pages_mixin, "get_page_content") as get_page_content,
            pytest.raises(ValueError, match="parent is '100', expected '222'"),
        ):
            pages_mixin.move_page(page_id=page_id, target_parent_id=target_parent_id)

        get_page_content.assert_not_called()

    def test_move_page_api_error(self, pages_mixin):
        """Test that API errors are propagated correctly."""
        page_id = "111"
        target_space_key = "BADSPACE"

        pages_mixin.confluence.move_page.side_effect = Exception(
            "API error: space not found"
        )

        with pytest.raises(Exception, match="Failed to move page"):
            pages_mixin.move_page(page_id=page_id, target_space_key=target_space_key)

    def test_move_page_uses_v2_adapter_for_oauth(self, pages_mixin):
        """Test that move_page uses v2 adapter for OAuth authentication."""
        page_id = "111"
        target_parent_id = "222"

        mock_v2_adapter = MagicMock()
        mock_v2_adapter.move_page.return_value = None

        mock_moved_page = ConfluencePage(
            id=page_id,
            title="OAuth Moved Page",
            content="Content",
            space={"key": "PROJ", "name": "Project"},
            version={"number": 2},
        )

        with (
            patch.object(
                type(pages_mixin),
                "_v2_adapter",
                new_callable=lambda: property(lambda self: mock_v2_adapter),
            ),
            patch.object(pages_mixin, "get_page_content", return_value=mock_moved_page),
        ):
            result = pages_mixin.move_page(
                page_id=page_id,
                target_parent_id=target_parent_id,
            )

        # v2 adapter should be called instead of confluence.move_page
        mock_v2_adapter.move_page.assert_called_once_with(
            page_id=page_id,
            position="append",
            target_id=target_parent_id,
        )
        pages_mixin.confluence.move_page.assert_not_called()
        assert isinstance(result, ConfluencePage)


class TestGetPageVersionDiff:
    """Tests for the get_page_version_diff method."""

    @pytest.fixture
    def pages_mixin(self, confluence_client):
        """Create a PagesMixin instance for testing."""
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = PagesMixin()
            mixin.confluence = confluence_client.confluence
            mixin.config = confluence_client.config
            mixin.preprocessor = confluence_client.preprocessor
            return mixin

    def _make_page(self, content: str, title: str = "Test Page") -> ConfluencePage:
        """Create a ConfluencePage with given content."""
        return ConfluencePage(
            id="12345",
            title=title,
            content=content,
        )

    def test_diff_shows_additions_and_removals(self, pages_mixin):
        """Test that diff output contains expected additions and removals."""
        old_content = "Line 1\nLine 2\nLine 3"
        new_content = "Line 1\nLine 2 modified\nLine 3\nLine 4"

        pages_mixin.get_page_history = MagicMock(
            side_effect=lambda page_id, version, convert_to_markdown=True: (
                self._make_page(old_content)
                if version == 1
                else self._make_page(new_content)
            )
        )

        result = pages_mixin.get_page_version_diff(
            page_id="12345", from_version=1, to_version=2
        )

        assert result["page_id"] == "12345"
        assert result["title"] == "Test Page"
        assert result["from_version"] == 1
        assert result["to_version"] == 2
        diff = result["diff"]
        assert "-Line 2" in diff
        assert "+Line 2 modified" in diff
        assert "+Line 4" in diff

    def test_diff_identical_content(self, pages_mixin):
        """Test that identical content produces empty diff."""
        content = "Same content\nOn multiple lines"

        pages_mixin.get_page_history = MagicMock(return_value=self._make_page(content))

        result = pages_mixin.get_page_version_diff(
            page_id="12345", from_version=1, to_version=2
        )

        assert result["page_id"] == "12345"
        assert result["from_version"] == 1
        assert result["to_version"] == 2
        assert result["diff"] == ""

    def test_versions_passed_correctly(self, pages_mixin):
        """Test that from_version and to_version are passed to get_page_history."""
        content = "Some content"
        pages_mixin.get_page_history = MagicMock(return_value=self._make_page(content))

        pages_mixin.get_page_version_diff(page_id="99999", from_version=3, to_version=7)

        calls = pages_mixin.get_page_history.call_args_list
        assert len(calls) == 2
        assert calls[0].kwargs["page_id"] == "99999"
        assert calls[0].kwargs["version"] == 3
        assert calls[1].kwargs["page_id"] == "99999"
        assert calls[1].kwargs["version"] == 7

    def test_diff_complete_replacement(self, pages_mixin):
        """Test diff when content is completely different."""
        old_content = "Old line 1\nOld line 2"
        new_content = "New line 1\nNew line 2"

        pages_mixin.get_page_history = MagicMock(
            side_effect=lambda page_id, version, convert_to_markdown=True: (
                self._make_page(old_content)
                if version == 1
                else self._make_page(new_content)
            )
        )

        result = pages_mixin.get_page_version_diff(
            page_id="12345", from_version=1, to_version=2
        )

        diff = result["diff"]
        assert "-Old line 1" in diff
        assert "-Old line 2" in diff
        assert "+New line 1" in diff
        assert "+New line 2" in diff


class TestPageWidth:
    """Tests for page layout width functionality."""

    @pytest.fixture
    def pages_mixin(self, confluence_client):
        """Create a PagesMixin instance for testing."""
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = PagesMixin()
            mixin.confluence = confluence_client.confluence
            mixin.config = confluence_client.config
            mixin.preprocessor = confluence_client.preprocessor
            mixin.config.url = "https://confluence.example.com"
            mixin.config.auth_type = "pat"
            mixin.config.personal_token = "test_pat"
            return mixin

    def test_get_page_width_full_width(self, pages_mixin):
        """Test getting full-width page layout."""
        page_id = "page_full_width_123"

        mock_properties = {
            "results": [{"key": "content-appearance-published", "value": "full-width"}]
        }

        with patch.object(pages_mixin.confluence, "get_page_properties") as mock_get:
            mock_get.return_value = mock_properties

            result = pages_mixin._get_page_width(page_id)

            mock_get.assert_called_once_with(page_id)
            assert result == "full-width"

    def test_get_page_width_supports_v5_property_list(self, pages_mixin):
        """Read page properties when the client returns the v5 list shape."""
        pages_mixin.confluence.get_page_properties.return_value = [
            {
                "key": "content-appearance-published",
                "value": "full-width",
            }
        ]

        assert pages_mixin._get_page_width("page_full_width_123") == "full-width"

    def test_get_page_width_fixed_width(self, pages_mixin):
        """Test getting max page layout."""
        page_id = "page_fixed_width_123"

        mock_properties = {
            "results": [{"key": "content-appearance-draft", "value": "max"}]
        }

        with patch.object(pages_mixin.confluence, "get_page_properties") as mock_get:
            mock_get.return_value = mock_properties

            result = pages_mixin._get_page_width(page_id)

            mock_get.assert_called_once_with(page_id)
            assert result == "max"

    def test_get_page_width_not_set(self, pages_mixin):
        """Test getting page width when no property is set."""
        page_id = "page_no_width_123"

        mock_properties = {"results": [{"key": "other-property", "value": "value"}]}

        with patch.object(pages_mixin.confluence, "get_page_properties") as mock_get:
            mock_get.return_value = mock_properties

            result = pages_mixin._get_page_width(page_id)

            assert result is None

    def test_set_page_width_full_width_new_property(self, pages_mixin):
        """Test setting page to full-width when property doesn't exist yet."""
        page_id = "page_set_full_123"

        with (
            patch.object(
                pages_mixin.confluence,
                "get_page_property",
                side_effect=Exception("Not found"),
            ),
            patch.object(pages_mixin.confluence, "set_page_property") as mock_set,
        ):
            result = pages_mixin._set_page_width(page_id, "full-width")

            assert mock_set.call_count == 2
            calls = mock_set.call_args_list
            assert calls[0][0][0] == page_id
            assert calls[0][0][1]["key"] == "content-appearance-published"
            assert calls[0][0][1]["value"] == "full-width"
            assert "version" not in calls[0][0][1]
            assert calls[1][0][1]["key"] == "content-appearance-draft"
            assert result is True

    def test_set_page_width_full_width_existing_property(self, pages_mixin):
        """Test setting page to full-width when property already exists."""
        page_id = "page_set_full_existing_123"

        existing_property = {
            "key": "content-appearance-published",
            "value": "default",
            "version": {"number": 3},
        }

        with (
            patch.object(
                pages_mixin.confluence,
                "get_page_property",
                return_value=existing_property,
            ),
            patch.object(pages_mixin.confluence, "update_page_property") as mock_update,
        ):
            result = pages_mixin._set_page_width(page_id, "full-width")

            assert mock_update.call_count == 2
            calls = mock_update.call_args_list
            assert calls[0][0][0] == page_id
            assert calls[0][0][1]["key"] == "content-appearance-published"
            assert calls[0][0][1]["value"] == "full-width"
            assert calls[0][0][1]["version"] == {"number": 4}
            assert result is True

    def test_set_page_width_max(self, pages_mixin):
        """Test setting page to max."""
        page_id = "page_set_max_123"

        with (
            patch.object(
                pages_mixin.confluence,
                "get_page_property",
                side_effect=Exception("Not found"),
            ),
            patch.object(pages_mixin.confluence, "set_page_property") as mock_set,
        ):
            result = pages_mixin._set_page_width(page_id, "max")

            assert mock_set.call_count == 2
            calls = mock_set.call_args_list
            assert calls[0][0][1]["value"] == "max"
            assert result is True

    def test_set_page_width_default(self, pages_mixin):
        """Test setting page to default width."""
        page_id = "page_set_default_123"

        with (
            patch.object(
                pages_mixin.confluence,
                "get_page_property",
                side_effect=Exception("Not found"),
            ),
            patch.object(pages_mixin.confluence, "set_page_property") as mock_set,
        ):
            result = pages_mixin._set_page_width(page_id, "default")

            assert mock_set.call_count == 2
            calls = mock_set.call_args_list
            assert calls[0][0][1]["value"] == "default"
            assert calls[1][0][1]["value"] == "default"
            assert result is True

    def test_set_page_width_invalid_value(self, pages_mixin):
        """Test that invalid width values are rejected."""
        page_id = "page_invalid_width_123"

        result = pages_mixin._set_page_width(page_id, "invalid-width")

        assert result is False

    def test_set_page_width_remove(self, pages_mixin):
        """Test removing page width (reset to default)."""
        page_id = "page_remove_width_123"

        with patch.object(
            pages_mixin.confluence, "delete_page_property"
        ) as mock_delete:
            result = pages_mixin._set_page_width(page_id, None)

            assert mock_delete.call_count == 2
            assert result is True

    def test_get_page_content_includes_width(self, pages_mixin):
        """Test that get_page_content includes page width."""
        page_id = "page_with_width_123"

        with (
            patch.object(pages_mixin.confluence, "get_page_by_id") as mock_get,
            patch.object(pages_mixin, "_get_page_emoji") as mock_emoji,
            patch.object(pages_mixin, "_get_page_width") as mock_width,
            patch.object(
                pages_mixin.preprocessor, "process_html_content"
            ) as mock_process,
        ):
            mock_get.return_value = {
                "id": page_id,
                "title": "Test Page",
                "body": {"storage": {"value": "<p>Content</p>"}},
                "version": {"number": 1},
                "space": {"key": "TEST"},
            }
            mock_emoji.return_value = "\U0001f4c4"
            mock_width.return_value = "full-width"
            mock_process.return_value = ("<p>Content</p>", "Content")

            page = pages_mixin.get_page_content(page_id)

            mock_width.assert_called_once_with(page_id)
            assert page.page_width == "full-width"


class TestCopyPage:
    """Tests for copying Confluence pages."""

    @pytest.fixture
    def pages_mixin(self, confluence_client):
        """Create a PagesMixin instance for testing."""
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = PagesMixin()
            mixin.confluence = confluence_client.confluence
            mixin.config = confluence_client.config
            mixin.preprocessor = confluence_client.preprocessor
            return mixin

    def test_copy_page_cloud_uses_native_copy_endpoint(self, pages_mixin):
        """Cloud copies use the native v1 copy endpoint."""
        pages_mixin.config.url = "https://example.atlassian.net/wiki"
        pages_mixin.config.auth_type = "basic"
        pages_mixin.confluence.post.return_value = {"id": "copy-123"}

        with patch.object(pages_mixin, "get_page_content") as mock_get_page:
            mock_get_page.return_value = ConfluencePage(
                id="copy-123",
                title="Copied Page",
            )

            page = pages_mixin.copy_page(
                source_page_id="source-123",
                destination_space_key="DEST",
                new_title="Copied Page",
                destination_parent_id="parent-123",
                copy_attachments=False,
            )

        pages_mixin.confluence.post.assert_called_once_with(
            "https://example.atlassian.net/wiki/rest/api/content/source-123/copy",
            data={
                "copyAttachments": False,
                "copyPermissions": False,
                "copyProperties": False,
                "copyLabels": False,
                "pageTitle": "Copied Page",
                "destination": {"type": "parent_page", "value": "parent-123"},
            },
            absolute=True,
        )
        mock_get_page.assert_called_once_with("copy-123")
        assert page.id == "copy-123"

    def test_copy_page_cloud_oauth_uses_gateway_wiki_path(self, pages_mixin):
        """Cloud OAuth copy calls include /wiki on the API gateway URL."""
        pages_mixin.config.auth_type = "oauth"
        pages_mixin.confluence.url = "https://api.atlassian.com/ex/confluence/cloud-1"
        pages_mixin.confluence.post.return_value = {"id": "copy-123"}

        with patch.object(pages_mixin, "get_page_content") as mock_get_page:
            mock_get_page.return_value = ConfluencePage(
                id="copy-123",
                title="Copied Page",
            )

            pages_mixin.copy_page(
                source_page_id="source-123",
                destination_space_key="DEST",
                new_title="Copied Page",
            )

        assert (
            pages_mixin.confluence.post.call_args.args[0]
            == "https://api.atlassian.com/ex/confluence/cloud-1/wiki"
            "/rest/api/content/source-123/copy"
        )

    def test_copy_page_server_dc_falls_back_to_create_page(self, pages_mixin):
        """Server/DC copies fetch storage and create a new page manually."""
        pages_mixin.config.url = "https://confluence.example.com"
        pages_mixin.config.auth_type = "pat"
        pages_mixin.confluence.get_page_by_id.return_value = {
            "body": {"storage": {"value": "<p>Source</p>"}},
        }
        pages_mixin.confluence.create_page.return_value = {"id": "copy-456"}

        with patch.object(pages_mixin, "get_page_content") as mock_get_page:
            mock_get_page.return_value = ConfluencePage(
                id="copy-456",
                title="Copied Page",
            )

            page = pages_mixin.copy_page(
                source_page_id="source-456",
                destination_space_key="DEST",
                new_title="Copied Page",
                destination_parent_id="parent-456",
            )

        pages_mixin.confluence.get_page_by_id.assert_called_once_with(
            "source-456", expand="body.storage,version,space"
        )
        pages_mixin.confluence.create_page.assert_called_once_with(
            space="DEST",
            title="Copied Page",
            body="<p>Source</p>",
            representation="storage",
            parent_id="parent-456",
        )
        mock_get_page.assert_called_once_with("copy-456")
        assert page.id == "copy-456"


class TestPageHierarchy:
    """Tests for page hierarchy and navigation methods."""

    @pytest.fixture
    def pages_mixin(self, confluence_client):
        """Create a PagesMixin instance for testing."""
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = PagesMixin()
            mixin.confluence = confluence_client.confluence
            mixin.config = confluence_client.config
            mixin.preprocessor = confluence_client.preprocessor
            return mixin

    @staticmethod
    def _raw_response(pages: list[dict], next_link: str | None = None) -> dict:
        """Build a mock get_all_pages_from_space_raw response."""
        resp: dict = {"results": pages}
        if next_link:
            resp["_links"] = {"next": next_link}
        return resp

    def test_get_space_page_tree_empty(self, pages_mixin):
        """Test get_space_page_tree with no pages."""
        pages_mixin.confluence.get_all_pages_from_space_raw = MagicMock(
            return_value=self._raw_response([])
        )

        result = pages_mixin.get_space_page_tree("EMPTY")

        assert isinstance(result, dict)
        assert result["space_key"] == "EMPTY"
        assert result["total_pages"] == 0
        assert result["has_more"] is False
        assert result["pages"] == []

    def test_get_space_page_tree_single_root(self, pages_mixin):
        """Test get_space_page_tree with single root page."""
        mock_page = {
            "id": "123",
            "title": "Root Page",
            "ancestors": [],
            "extensions": {"position": 0},
        }
        pages_mixin.confluence.get_all_pages_from_space_raw = MagicMock(
            return_value=self._raw_response([mock_page])
        )

        result = pages_mixin.get_space_page_tree("TEST")

        assert result["space_key"] == "TEST"
        assert result["total_pages"] == 1
        assert result["has_more"] is False
        assert len(result["pages"]) == 1
        page = result["pages"][0]
        assert page["id"] == "123"
        assert page["title"] == "Root Page"
        assert page["parent_id"] is None
        assert page["depth"] == 0
        assert page["position"] == 0

    def test_get_space_page_tree_with_children(self, pages_mixin):
        """Test get_space_page_tree returns parent_id and depth correctly."""
        mock_pages = [
            {
                "id": "123",
                "title": "Parent Page",
                "ancestors": [],
                "extensions": {"position": 0},
            },
            {
                "id": "456",
                "title": "Child Page",
                "ancestors": [{"id": "123"}],
                "extensions": {"position": 0},
            },
        ]
        pages_mixin.confluence.get_all_pages_from_space_raw = MagicMock(
            return_value=self._raw_response(mock_pages)
        )

        result = pages_mixin.get_space_page_tree("TEST")

        assert result["total_pages"] == 2
        pages = result["pages"]

        parent = next(p for p in pages if p["id"] == "123")
        child = next(p for p in pages if p["id"] == "456")

        assert parent["parent_id"] is None
        assert parent["depth"] == 0
        assert child["parent_id"] == "123"
        assert child["depth"] == 1

        parent_idx = pages.index(parent)
        child_idx = pages.index(child)
        assert parent_idx < child_idx

    def test_get_space_page_tree_sorting(self, pages_mixin):
        """Test that pages are sorted by depth then position."""
        mock_pages = [
            {
                "id": "789",
                "title": "Third Page",
                "ancestors": [],
                "extensions": {"position": 2},
            },
            {
                "id": "123",
                "title": "First Page",
                "ancestors": [],
                "extensions": {"position": 0},
            },
            {
                "id": "456",
                "title": "Second Page",
                "ancestors": [],
                "extensions": {"position": 1},
            },
        ]
        pages_mixin.confluence.get_all_pages_from_space_raw = MagicMock(
            return_value=self._raw_response(mock_pages)
        )

        result = pages_mixin.get_space_page_tree("TEST")

        pages = result["pages"]
        assert pages[0]["id"] == "123"  # position 0
        assert pages[1]["id"] == "456"  # position 1
        assert pages[2]["id"] == "789"  # position 2

    def test_get_space_page_tree_string_position_none(self, pages_mixin):
        """Test that string 'none' positions don't cause TypeError.

        Confluence DC/Server returns position as the string "none" for
        pages without explicit ordering. Mixed with integer positions,
        this previously caused TypeError in the sort key (gh-1319).
        """
        mock_pages = [
            {
                "id": "1",
                "title": "Ordered Page",
                "ancestors": [],
                "extensions": {"position": 0},
            },
            {
                "id": "2",
                "title": "Unordered Page",
                "ancestors": [],
                "extensions": {"position": "none"},
            },
            {
                "id": "3",
                "title": "Another Ordered",
                "ancestors": [],
                "extensions": {"position": 1},
            },
            {
                "id": "4",
                "title": "Numeric String",
                "ancestors": [],
                "extensions": {"position": "5"},
            },
        ]
        pages_mixin.confluence.get_all_pages_from_space_raw = MagicMock(
            return_value=self._raw_response(mock_pages)
        )

        result = pages_mixin.get_space_page_tree("TEST")

        pages = result["pages"]
        assert len(pages) == 4
        # Integer positions are preserved
        assert pages[0]["id"] == "1"
        assert pages[0]["position"] == 0
        # Numeric string is coerced to int
        p4 = next(p for p in pages if p["id"] == "4")
        assert p4["position"] == 5
        # String "none" is normalized to None and sorted last
        p2 = next(p for p in pages if p["id"] == "2")
        assert p2["position"] is None

    def test_pagination_multiple_batches(self, pages_mixin):
        """Test that pagination fetches across multiple API batches."""
        batch1 = [
            {
                "id": str(i),
                "title": f"Page {i}",
                "ancestors": [],
                "extensions": {"position": i},
            }
            for i in range(3)
        ]
        batch2 = [
            {
                "id": str(i),
                "title": f"Page {i}",
                "ancestors": [],
                "extensions": {"position": i},
            }
            for i in range(3, 5)
        ]
        pages_mixin.confluence.get_all_pages_from_space_raw = MagicMock(
            side_effect=[
                self._raw_response(batch1, next_link="/rest/api/content?start=3"),
                self._raw_response(batch2),  # no next link = last batch
            ]
        )

        result = pages_mixin.get_space_page_tree("TEST", limit=500)

        assert result["total_pages"] == 5
        assert result["has_more"] is False
        assert pages_mixin.confluence.get_all_pages_from_space_raw.call_count == 2

        # Verify correct start offsets were passed to each batch
        calls = pages_mixin.confluence.get_all_pages_from_space_raw.call_args_list
        assert calls[0].kwargs["start"] == 0
        assert calls[1].kwargs["start"] == 3

    def test_pagination_respects_limit_ceiling(self, pages_mixin):
        """Test has_more=True when limit reached but more pages exist."""
        # 3 pages in batch, limit=3, and next_link exists
        batch = [
            {
                "id": str(i),
                "title": f"Page {i}",
                "ancestors": [],
                "extensions": {"position": i},
            }
            for i in range(3)
        ]
        pages_mixin.confluence.get_all_pages_from_space_raw = MagicMock(
            return_value=self._raw_response(
                batch, next_link="/rest/api/content?start=3"
            )
        )

        result = pages_mixin.get_space_page_tree("TEST", limit=3)

        assert result["total_pages"] == 3
        assert result["has_more"] is True
        assert result["next_start"] == 3

    def test_pagination_exhausted_before_limit(self, pages_mixin):
        """Test has_more=False when all pages fetched before hitting limit."""
        batch = [
            {
                "id": "1",
                "title": "Only Page",
                "ancestors": [],
                "extensions": {"position": 0},
            }
        ]
        pages_mixin.confluence.get_all_pages_from_space_raw = MagicMock(
            return_value=self._raw_response(batch)  # no next link
        )

        result = pages_mixin.get_space_page_tree("TEST", limit=500)

        assert result["total_pages"] == 1
        assert result["has_more"] is False
        assert "next_start" not in result

    def test_pagination_stops_on_empty_batch(self, pages_mixin):
        """Test that pagination terminates when API returns empty results."""
        batch1 = [
            {
                "id": "1",
                "title": "Page 1",
                "ancestors": [],
                "extensions": {"position": 0},
            }
        ]
        pages_mixin.confluence.get_all_pages_from_space_raw = MagicMock(
            side_effect=[
                self._raw_response(batch1, next_link="/rest/api/content?start=1"),
                self._raw_response([]),  # empty batch
            ]
        )

        result = pages_mixin.get_space_page_tree("TEST", limit=500)

        assert result["total_pages"] == 1
        assert result["has_more"] is False

    def test_pagination_api_cap_smaller_than_limit(self, pages_mixin):
        """Test correct pagination when API caps below requested limit.

        Simulates Confluence's ~200 result server-side cap: even though
        we request more, each batch returns at most the cap amount.
        """
        # Simulate: limit=500, API caps at 3 per batch, space has 7 pages
        batches = [
            [
                {
                    "id": str(i),
                    "title": f"Page {i}",
                    "ancestors": [],
                    "extensions": {"position": i},
                }
                for i in range(0, 3)
            ],
            [
                {
                    "id": str(i),
                    "title": f"Page {i}",
                    "ancestors": [],
                    "extensions": {"position": i},
                }
                for i in range(3, 6)
            ],
            [
                {
                    "id": "6",
                    "title": "Page 6",
                    "ancestors": [],
                    "extensions": {"position": 6},
                }
            ],
        ]
        pages_mixin.confluence.get_all_pages_from_space_raw = MagicMock(
            side_effect=[
                self._raw_response(batches[0], next_link="/rest/api/content?start=3"),
                self._raw_response(batches[1], next_link="/rest/api/content?start=6"),
                self._raw_response(batches[2]),  # last batch, no next
            ]
        )

        result = pages_mixin.get_space_page_tree("TEST", limit=500)

        assert result["total_pages"] == 7
        assert result["has_more"] is False
        assert pages_mixin.confluence.get_all_pages_from_space_raw.call_count == 3

    def test_pagination_missing_links_treated_as_last_page(self, pages_mixin):
        """Test that missing _links in response is treated as no more pages."""
        batch = [
            {
                "id": "1",
                "title": "Page 1",
                "ancestors": [],
                "extensions": {"position": 0},
            }
        ]
        # Response has no _links key at all
        pages_mixin.confluence.get_all_pages_from_space_raw = MagicMock(
            return_value={"results": batch}
        )

        result = pages_mixin.get_space_page_tree("TEST", limit=500)

        assert result["total_pages"] == 1
        assert result["has_more"] is False

    def test_expand_uses_ancestors_only(self, pages_mixin):
        """Test that the API call uses only 'ancestors' expand parameter."""
        pages_mixin.confluence.get_all_pages_from_space_raw = MagicMock(
            return_value=self._raw_response([])
        )

        pages_mixin.get_space_page_tree("TEST")

        call_kwargs = pages_mixin.confluence.get_all_pages_from_space_raw.call_args
        assert call_kwargs.kwargs.get("expand") == "ancestors"

    def test_pagination_limit_one(self, pages_mixin):
        """Test degenerate limit=1 boundary case."""
        batch = [
            {
                "id": "1",
                "title": "Page 1",
                "ancestors": [],
                "extensions": {"position": 0},
            }
        ]
        pages_mixin.confluence.get_all_pages_from_space_raw = MagicMock(
            return_value=self._raw_response(
                batch, next_link="/rest/api/content?start=1"
            )
        )

        result = pages_mixin.get_space_page_tree("TEST", limit=1)

        assert result["total_pages"] == 1
        assert result["has_more"] is True
        assert result["next_start"] == 1
        # Should request exactly 1 page
        call_kwargs = pages_mixin.confluence.get_all_pages_from_space_raw.call_args
        assert call_kwargs.kwargs["limit"] == 1

    def test_pagination_links_without_next_key(self, pages_mixin):
        """Test response where _links exists but next is absent."""
        batch = [
            {
                "id": "1",
                "title": "Page 1",
                "ancestors": [],
                "extensions": {"position": 0},
            }
        ]
        # _links present with 'self' but no 'next'
        pages_mixin.confluence.get_all_pages_from_space_raw = MagicMock(
            return_value={
                "results": batch,
                "_links": {"self": "/rest/api/content?spaceKey=TEST"},
            }
        )

        result = pages_mixin.get_space_page_tree("TEST", limit=500)

        assert result["total_pages"] == 1
        assert result["has_more"] is False


class TestUpdatePageSection:
    """Tests for PagesMixin.update_page_section."""

    @pytest.fixture
    def pages_mixin(self, confluence_client):
        """Create a PagesMixin instance for testing."""
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = PagesMixin()
            mixin.confluence = confluence_client.confluence
            mixin.config = confluence_client.config
            mixin.preprocessor = confluence_client.preprocessor
            return mixin

    def _make_page(self, page_id: str, title: str, storage_html: str) -> ConfluencePage:
        return ConfluencePage(
            id=page_id,
            title=title,
            content=storage_html,
            space={"key": "PROJ", "name": "Project"},
            version={"number": 1},
        )

    def test_replaces_section_content(self, pages_mixin):
        """Section body is replaced; heading and surrounding content are kept."""
        storage = (
            "<h1>Intro</h1><p>intro text</p>"
            "<h2>Target Section</h2><p>old content</p>"
            "<h2>Another Section</h2><p>other content</p>"
        )
        raw_page = self._make_page("123", "My Page", storage)
        updated_page = self._make_page("123", "My Page", "updated")

        pages_mixin.preprocessor.markdown_to_confluence_storage.return_value = (
            "<p>new content</p>"
        )

        with (
            patch.object(pages_mixin, "get_page_content", return_value=raw_page),
            patch.object(
                pages_mixin, "update_page", return_value=updated_page
            ) as mock_update,
        ):
            result = pages_mixin.update_page_section(
                page_id="123",
                heading_text="Target Section",
                new_content="new content",
            )

        assert result is updated_page
        call_body: str = mock_update.call_args.kwargs["body"]
        # Heading preserved
        assert "<h2>Target Section</h2>" in call_body
        # New content inserted
        assert "<p>new content</p>" in call_body
        # Old content removed
        assert "old content" not in call_body
        # Sibling section untouched
        assert "<h2>Another Section</h2>" in call_body
        assert "<p>other content</p>" in call_body
        # Written back as storage format
        assert mock_update.call_args.kwargs["is_markdown"] is False
        assert mock_update.call_args.kwargs["content_representation"] == "storage"

    def test_passes_content_type_of_blogpost(self, pages_mixin):
        """The content type of the fetched blog post reaches update_page (#668)."""
        raw_page = self._make_page("1", "Blog", "<h2>A</h2><p>old</p>")
        raw_page.type = "blogpost"
        pages_mixin.preprocessor.markdown_to_confluence_storage.return_value = (
            "<p>new</p>"
        )

        with (
            patch.object(pages_mixin, "get_page_content", return_value=raw_page),
            patch.object(pages_mixin, "update_page") as mock_update,
        ):
            pages_mixin.update_page_section("1", "A", "new")

        assert mock_update.call_args.kwargs["content_type"] == "blogpost"

    def test_stops_at_same_level_heading(self, pages_mixin):
        """Content replacement stops at the next heading of the same level."""
        storage = (
            "<h2>Section A</h2><p>a content</p>"
            "<h2>Section B</h2><p>b content</p><h3>Sub</h3><p>sub</p>"
            "<h2>Section C</h2><p>c content</p>"
        )
        raw_page = self._make_page("1", "P", storage)
        updated_page = self._make_page("1", "P", "")

        pages_mixin.preprocessor.markdown_to_confluence_storage.return_value = (
            "<p>new b</p>"
        )

        with (
            patch.object(pages_mixin, "get_page_content", return_value=raw_page),
            patch.object(
                pages_mixin, "update_page", return_value=updated_page
            ) as mock_update,
        ):
            pages_mixin.update_page_section("1", "Section B", "new b")

        body: str = mock_update.call_args.kwargs["body"]
        assert "b content" not in body
        assert "<p>new b</p>" in body
        # Section C must be intact
        assert "<h2>Section C</h2>" in body
        assert "<p>c content</p>" in body
        # Section A must be intact
        assert "<h2>Section A</h2>" in body
        assert "<p>a content</p>" in body

    def test_heading_not_found_raises(self, pages_mixin):
        """ValueError is raised when heading text does not exist on the page."""
        raw_page = self._make_page("1", "P", "<h2>Existing</h2><p>content</p>")

        with patch.object(pages_mixin, "get_page_content", return_value=raw_page):
            with pytest.raises(ValueError, match="not found in page"):
                pages_mixin.update_page_section("1", "Nonexistent Heading", "data")

    def test_page_title_as_heading_raises(self, pages_mixin):
        """The leading <h1> page title is refused instead of wiping the page."""
        storage = (
            "<h1>My Page</h1><p>intro</p>"
            "<h2>Section A</h2><p>a content</p>"
            "<h2>Section B</h2><p>b content</p>"
        )
        raw_page = self._make_page("1", "My Page", storage)

        with (
            patch.object(pages_mixin, "get_page_content", return_value=raw_page),
            patch.object(pages_mixin, "update_page") as mock_update,
        ):
            with pytest.raises(ValueError, match="is the title of page"):
                pages_mixin.update_page_section("1", "My Page", "new body")

        mock_update.assert_not_called()

    def test_section_heading_matching_title_is_used(self, pages_mixin):
        """An h2 whose text equals the page title is still a real section."""
        storage = (
            "<h1>My Page</h1><p>intro</p>"
            "<h2>My Page</h2><p>old</p>"
            "<h2>Other</h2><p>other</p>"
        )
        raw_page = self._make_page("1", "My Page", storage)
        updated_page = self._make_page("1", "My Page", "")

        pages_mixin.preprocessor.markdown_to_confluence_storage.return_value = (
            "<p>new</p>"
        )

        with (
            patch.object(pages_mixin, "get_page_content", return_value=raw_page),
            patch.object(
                pages_mixin, "update_page", return_value=updated_page
            ) as mock_update,
        ):
            pages_mixin.update_page_section("1", "My Page", "new")

        body: str = mock_update.call_args.kwargs["body"]
        assert "<p>intro</p>" in body
        assert "<p>new</p>" in body
        assert "<p>old</p>" not in body
        assert "<h2>Other</h2>" in body
        assert "<p>other</p>" in body

    def test_invalid_content_format_raises(self, pages_mixin):
        """ValueError is raised for unsupported content_format values."""
        with pytest.raises(ValueError, match="Invalid content_format"):
            pages_mixin.update_page_section(
                "1", "Heading", "content", content_format="wiki"
            )

    def test_macros_outside_section_preserved(self, pages_mixin):
        """Confluence macros outside the target section survive the update."""
        macro = (
            '<ac:structured-macro ac:name="toc">'
            '<ac:parameter ac:name="maxLevel">3</ac:parameter>'
            "</ac:structured-macro>"
        )
        storage = f"{macro}<h2>Section</h2><p>old</p><h2>Other</h2><p>other</p>"
        raw_page = self._make_page("1", "P", storage)
        updated_page = self._make_page("1", "P", "")

        pages_mixin.preprocessor.markdown_to_confluence_storage.return_value = (
            "<p>new</p>"
        )

        with (
            patch.object(pages_mixin, "get_page_content", return_value=raw_page),
            patch.object(
                pages_mixin, "update_page", return_value=updated_page
            ) as mock_update,
        ):
            pages_mixin.update_page_section("1", "Section", "new")

        body: str = mock_update.call_args.kwargs["body"]
        assert 'ac:name="toc"' in body

    def test_storage_format_content_not_converted(self, pages_mixin):
        """Storage content is inserted without markdown conversion."""
        raw_page = self._make_page("1", "P", "<h2>Section</h2><p>old</p>")
        updated_page = self._make_page("1", "P", "")

        with (
            patch.object(pages_mixin, "get_page_content", return_value=raw_page),
            patch.object(pages_mixin, "update_page", return_value=updated_page),
        ):
            pages_mixin.update_page_section(
                "1",
                "Section",
                "<p>raw storage</p>",
                content_format="storage",
            )

        pages_mixin.preprocessor.markdown_to_confluence_storage.assert_not_called()

    @pytest.mark.parametrize(
        ("wrapper", "marker"),
        [
            (
                '<ac:structured-macro ac:name="excerpt">'
                "<ac:rich-text-body>{content}</ac:rich-text-body>"
                "</ac:structured-macro>",
                'ac:name="excerpt"',
            ),
            (
                '<ac:structured-macro ac:name="expand">'
                "<ac:rich-text-body>{content}</ac:rich-text-body>"
                "</ac:structured-macro>",
                'ac:name="expand"',
            ),
            (
                '<ac:layout><ac:layout-section ac:type="single">'
                "<ac:layout-cell>{content}</ac:layout-cell>"
                "</ac:layout-section></ac:layout>",
                "ac:layout-cell",
            ),
        ],
    )
    def test_structural_wrapper_with_same_level_heading_is_not_wiped(
        self, pages_mixin, wrapper, marker
    ):
        """A following structural wrapper with a peer heading is a boundary."""
        wrapped_section = wrapper.format(
            content="<h1>Notes</h1><ul><li>keep these notes</li></ul>"
        )
        storage = (
            "<h1>Agenda</h1>"
            "<ul><li>old agenda</li></ul>"
            f"{wrapped_section}"
            "<h1>Next steps</h1>"
            "<ul><li>follow up Friday</li></ul>"
        )
        raw_page = self._make_page("1", "P", storage)
        updated_page = self._make_page("1", "P", "")
        pages_mixin.preprocessor.markdown_to_confluence_storage.return_value = (
            "<ul><li>new agenda</li></ul>"
        )

        with (
            patch.object(pages_mixin, "get_page_content", return_value=raw_page),
            patch.object(
                pages_mixin, "update_page", return_value=updated_page
            ) as mock_update,
        ):
            pages_mixin.update_page_section("1", "Agenda", "new agenda")

        body: str = mock_update.call_args.kwargs["body"]
        assert "old agenda" not in body
        assert "new agenda" in body
        assert marker in body
        assert "<h1>Notes</h1>" in body
        assert "<li>keep these notes</li>" in body
        assert "<h1>Next steps</h1>" in body
        assert "<li>follow up Friday</li>" in body

    def test_heading_inside_excerpt_can_still_be_the_target(self, pages_mixin):
        """Updating a heading that lives inside an excerpt only replaces that section."""
        storage = (
            "<h1>Agenda</h1><ul><li>keep agenda</li></ul>"
            '<ac:structured-macro ac:name="excerpt">'
            "<ac:rich-text-body>"
            "<h1>Notes</h1><ul><li>old notes</li></ul>"
            "</ac:rich-text-body>"
            "</ac:structured-macro>"
            "<h1>Next steps</h1><ul><li>follow up Friday</li></ul>"
        )
        raw_page = self._make_page("1", "P", storage)
        updated_page = self._make_page("1", "P", "")
        pages_mixin.preprocessor.markdown_to_confluence_storage.return_value = (
            "<ul><li>new notes</li></ul>"
        )

        with (
            patch.object(pages_mixin, "get_page_content", return_value=raw_page),
            patch.object(
                pages_mixin, "update_page", return_value=updated_page
            ) as mock_update,
        ):
            pages_mixin.update_page_section("1", "Notes", "new notes")

        body: str = mock_update.call_args.kwargs["body"]
        assert "old notes" not in body
        assert "new notes" in body
        assert "keep agenda" in body
        assert "<h1>Next steps</h1>" in body
        assert "<li>follow up Friday</li>" in body

    def test_info_panel_with_heading_is_not_a_boundary(self, pages_mixin):
        """Non-structural wrappers with headings stay in the section body."""
        storage = (
            "<h1>Agenda</h1>"
            "<ul><li>old agenda</li></ul>"
            '<ac:structured-macro ac:name="info">'
            "<ac:rich-text-body>"
            "<h1>Note</h1><p>panel note</p>"
            "</ac:rich-text-body>"
            "</ac:structured-macro>"
            "<h1>Next steps</h1>"
            "<ul><li>follow up Friday</li></ul>"
        )
        raw_page = self._make_page("1", "P", storage)
        updated_page = self._make_page("1", "P", "")
        pages_mixin.preprocessor.markdown_to_confluence_storage.return_value = (
            "<ul><li>new agenda</li></ul>"
        )

        with (
            patch.object(pages_mixin, "get_page_content", return_value=raw_page),
            patch.object(
                pages_mixin, "update_page", return_value=updated_page
            ) as mock_update,
        ):
            pages_mixin.update_page_section("1", "Agenda", "new agenda")

        body: str = mock_update.call_args.kwargs["body"]
        assert "old agenda" not in body
        assert "panel note" not in body
        assert 'ac:name="info"' not in body
        assert "new agenda" in body
        assert "<h1>Next steps</h1>" in body


class TestGetSpacePageTreeCloudOAuth:
    """On Cloud OAuth the space page tree is read through the v2 API.

    Atlassian answers 410 Gone for the v1 space page listing on the OAuth
    gateway, so the tree must come from ``/spaces/{id}/pages``.
    """

    @pytest.fixture
    def pages_mixin(self, confluence_client):
        """Create a PagesMixin instance for testing."""
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = PagesMixin()
            mixin.confluence = confluence_client.confluence
            mixin.config = confluence_client.config
            mixin.preprocessor = confluence_client.preprocessor
            return mixin

    def test_tree_uses_v2_and_derives_depth(self, pages_mixin):
        """Pages come from the adapter; depth is walked within the set."""
        pages_mixin.config.auth_type = "oauth"
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as adapter_class:
            adapter = MagicMock()
            adapter_class.return_value = adapter
            adapter.get_space_pages_for_tree.return_value = {
                "pages": [
                    {"id": "1", "title": "Root", "parent_id": None, "position": 2},
                    {"id": "2", "title": "Child", "parent_id": "1", "position": 1},
                    {
                        "id": "3",
                        "title": "Grandchild",
                        "parent_id": "2",
                        "position": None,
                    },
                    {"id": "4", "title": "Orphan", "parent_id": "999", "position": 5},
                ],
                "has_more": True,
            }

            result = pages_mixin.get_space_page_tree("FDE", limit=4)

        adapter.get_space_pages_for_tree.assert_called_once_with("FDE", 4)
        pages_mixin.confluence.get_all_pages_from_space_raw.assert_not_called()
        assert result["space_key"] == "FDE"
        assert result["total_pages"] == 4
        assert result["has_more"] is True
        assert [p["id"] for p in result["pages"]] == ["1", "4", "2", "3"]
        assert {p["id"]: p["depth"] for p in result["pages"]} == {
            "1": 0,
            "4": 0,
            "2": 1,
            "3": 2,
        }
        assert result["pages"][0]["parent_id"] is None
        assert result["pages"][2]["parent_id"] == "1"

    def test_tree_empty_space_on_v2(self, pages_mixin):
        """An empty listing yields the empty tree shape."""
        pages_mixin.config.auth_type = "oauth"
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as adapter_class:
            adapter = MagicMock()
            adapter_class.return_value = adapter
            adapter.get_space_pages_for_tree.return_value = {
                "pages": [],
                "has_more": False,
            }

            result = pages_mixin.get_space_page_tree("EMPTY")

        assert result == {
            "space_key": "EMPTY",
            "total_pages": 0,
            "has_more": False,
            "pages": [],
        }


@pytest.mark.security_regression
def test_page_children_share_one_user_lookup_budget():
    """Child bodies converted in one call share the lookup budget and cache."""
    from mcp_atlassian.confluence.config import ConfluenceConfig
    from mcp_atlassian.preprocessing.base import MAX_USER_LOOKUPS_PER_CALL
    from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor

    def body(n: int) -> str:
        links = "".join(
            f'<ac:link><ri:user ri:account-id="acct-{i}" /></ac:link> '
            for i in [0, *range(n * 40 + 1, n * 40 + 40)]
        )
        return f"<p>{links}</p>"

    children = [
        {
            "id": str(n),
            "type": "page",
            "title": f"Child {n}",
            "body": {"storage": {"value": body(n)}},
        }
        for n in range(10)
    ]
    with patch(
        "mcp_atlassian.confluence.pages.ConfluenceClient.__init__", return_value=None
    ):
        mixin = PagesMixin()
    mixin.config = ConfluenceConfig(
        url="https://confluence.example.com", auth_type="pat", personal_token="x"
    )
    client = MagicMock(
        spec_set=[
            "get_page_child_by_type",
            "get_user_details_by_accountid",
            "get_user_details_by_userkey",
            "get_user_details_by_username",
        ]
    )
    client.get_page_child_by_type.side_effect = lambda **kw: (
        {"results": children} if kw["type"] == "page" else {"results": []}
    )
    client.get_user_details_by_accountid.side_effect = lambda ident: {
        "displayName": f"Name {ident}"
    }
    mixin.confluence = client
    mixin.preprocessor = ConfluencePreprocessor(base_url=mixin.config.url)

    pages = mixin.get_page_children("1", limit=50, expand="body.storage")

    lookups = client.get_user_details_by_accountid
    assert lookups.call_count == MAX_USER_LOOKUPS_PER_CALL
    assert [c.args for c in lookups.call_args_list].count(("acct-0",)) == 1
    assert len(pages) == 10
    assert all("@Name acct-0" in p.content for p in pages)


@pytest.mark.security_regression
def test_single_page_read_uses_the_call_lookup_cap():
    """A one-page call has the same per-call cap and looks each user up once."""
    from mcp_atlassian.confluence.config import ConfluenceConfig
    from mcp_atlassian.preprocessing.base import MAX_USER_LOOKUPS_PER_CALL
    from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor

    ids = [*range(MAX_USER_LOOKUPS_PER_CALL + 30), 0, 1, 2]
    body = (
        "<p>"
        + "".join(
            f'<ac:link><ri:user ri:account-id="acct-{i}" /></ac:link> ' for i in ids
        )
        + "</p>"
    )
    with patch(
        "mcp_atlassian.confluence.pages.ConfluenceClient.__init__", return_value=None
    ):
        mixin = PagesMixin()
    mixin.config = ConfluenceConfig(
        url="https://confluence.example.com", auth_type="pat", personal_token="x"
    )
    client = MagicMock(
        spec_set=[
            "get_page_by_id",
            "get_user_details_by_accountid",
            "get_user_details_by_userkey",
            "get_user_details_by_username",
        ]
    )
    client.get_page_by_id.return_value = {
        "id": "1",
        "title": "Page",
        "space": {"key": "TEST"},
        "body": {"storage": {"value": body}},
    }
    client.get_user_details_by_accountid.side_effect = lambda ident: {
        "displayName": f"Name {ident}"
    }
    mixin.confluence = client
    mixin.preprocessor = ConfluencePreprocessor(base_url=mixin.config.url)

    page = mixin.get_page_content("1")

    lookups = client.get_user_details_by_accountid
    assert lookups.call_count == MAX_USER_LOOKUPS_PER_CALL
    assert len({c.args for c in lookups.call_args_list}) == lookups.call_count
    assert "@Name acct-0" in page.content


def _cloud_v2_page(
    page_id: str = "987654321",
    title: str = "Cloud Page",
    body: str = "<p>Cloud body</p>",
    space_key: str = "PROJ",
    version: int = 4,
) -> dict:
    """v1-shaped page dict returned by the v2 adapter."""
    return {
        "id": page_id,
        "title": title,
        "type": "page",
        "status": "current",
        "space": {"key": space_key, "name": "Project"},
        "version": {"number": version},
        "body": {"storage": {"value": body, "representation": "storage"}},
        "children": {"attachment": {"results": []}},
    }


class TestPagesCloudReads:
    """Cloud page reads use REST API v2 for basic auth and OAuth."""

    @pytest.fixture
    def cloud_basic_pages_mixin(self, confluence_client):
        """PagesMixin configured for Confluence Cloud API-token auth."""
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = PagesMixin()
            mixin.confluence = confluence_client.confluence
            mixin.config = confluence_client.config
            mixin.preprocessor = confluence_client.preprocessor
            mixin.config.url = "https://example.atlassian.net/wiki"
            mixin.config.auth_type = "basic"
            mixin.config.username = "test_user"
            mixin.config.api_token = "test_token"
            return mixin

    @pytest.fixture
    def cloud_oauth_pages_mixin(self, oauth_confluence_client):
        """PagesMixin configured for Confluence Cloud OAuth."""
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = PagesMixin()
            mixin.confluence = oauth_confluence_client.confluence
            mixin.config = oauth_confluence_client.config
            mixin.preprocessor = oauth_confluence_client.preprocessor
            return mixin

    @pytest.mark.parametrize(
        "mixin_fixture",
        ["cloud_basic_pages_mixin", "cloud_oauth_pages_mixin"],
    )
    def test_get_page_content_uses_v2(self, mixin_fixture, request):
        """Cloud get-by-id uses v2 and does not call the retired v1 endpoint."""
        mixin = request.getfixturevalue(mixin_fixture)
        page_id = "987654321"
        mixin.preprocessor.process_html_content.return_value = (
            "<p>Cloud body</p>",
            "Cloud body",
        )

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.get_page.return_value = _cloud_v2_page(page_id=page_id)
            mock_v2_adapter.get_page_emoji.return_value = None
            mixin.confluence.get_page_properties.return_value = {"results": []}

            result = mixin.get_page_content(page_id, convert_to_markdown=True)

            mock_v2_adapter.get_page.assert_called_once_with(
                page_id=page_id,
                expand="body.storage,version,space,children.attachment,history",
            )
            mixin.confluence.get_page_by_id.assert_not_called()
            assert isinstance(result, ConfluencePage)
            assert result.id == page_id
            assert result.title == "Cloud Page"
            assert result.content == "Cloud body"
            assert result.space.key == "PROJ"
            assert result.version.number == 4

    def test_get_page_content_preserves_storage_format(self, cloud_basic_pages_mixin):
        """convert_to_markdown=False returns the v2 storage body unchanged."""
        mixin = cloud_basic_pages_mixin
        storage = (
            '<ac:structured-macro ac:name="info"><p>Keep me</p></ac:structured-macro>'
        )

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.get_page.return_value = _cloud_v2_page(body=storage)
            mock_v2_adapter.get_page_emoji.return_value = None
            mixin.confluence.get_page_properties.return_value = {"results": []}

            result = mixin.get_page_content("987654321", convert_to_markdown=False)

            assert result.content == storage
            mixin.preprocessor.process_html_content.assert_not_called()

    def test_get_page_content_includes_emoji_metadata(self, cloud_basic_pages_mixin):
        """Cloud basic auth reads emoji through the v2 properties API."""
        mixin = cloud_basic_pages_mixin
        mixin.preprocessor.process_html_content.return_value = (
            "<p>Cloud body</p>",
            "Cloud body",
        )

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.get_page.return_value = _cloud_v2_page()
            mock_v2_adapter.get_page_emoji.return_value = "📘"
            mixin.confluence.get_page_properties.return_value = {"results": []}

            result = mixin.get_page_content("987654321")

            mock_v2_adapter.get_page_emoji.assert_called_once_with("987654321")
            mixin.confluence.get_page_properties.assert_called()
            assert result.emoji == "📘"
            metadata = result.to_simplified_dict()
            assert metadata["title"] == "Cloud Page"
            assert metadata["space"]["key"] == "PROJ"
            assert metadata["version"] == 4

    def test_get_page_content_missing_body(self, cloud_basic_pages_mixin):
        """A v2 page without a body still returns a ConfluencePage."""
        mixin = cloud_basic_pages_mixin
        page = _cloud_v2_page()
        page["body"] = None
        mixin.preprocessor.process_html_content.return_value = ("", "")

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.get_page.return_value = page
            mock_v2_adapter.get_page_emoji.return_value = None
            mixin.confluence.get_page_properties.return_value = {"results": []}

            result = mixin.get_page_content("987654321")

            assert isinstance(result, ConfluencePage)
            assert result.content == ""

    def test_get_page_content_missing_page_raises(self, cloud_basic_pages_mixin):
        """A missing Cloud page surfaces the v2 lookup failure."""
        mixin = cloud_basic_pages_mixin

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.get_page.side_effect = ValueError(
                "Failed to get page '404404': 404"
            )

            with pytest.raises(Exception, match="Error retrieving page content"):
                mixin.get_page_content("404404")

            mixin.confluence.get_page_by_id.assert_not_called()

    def test_get_page_content_auth_error(self, cloud_basic_pages_mixin):
        """Cloud v2 401 responses become authentication errors."""
        from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError

        mixin = cloud_basic_pages_mixin
        mock_response = MagicMock()
        mock_response.status_code = 401
        http_error = HTTPError()
        http_error.response = mock_response

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.get_page.side_effect = http_error

            with pytest.raises(
                MCPAtlassianAuthenticationError,
                match="Authentication failed for Confluence API",
            ):
                mixin.get_page_content("987654321")

    @pytest.mark.parametrize(
        "mixin_fixture",
        ["cloud_basic_pages_mixin", "cloud_oauth_pages_mixin"],
    )
    def test_get_page_by_title_uses_v2(self, mixin_fixture, request):
        """Cloud title+space lookup uses the v2 adapter."""
        mixin = request.getfixturevalue(mixin_fixture)
        mixin.preprocessor.process_html_content.return_value = (
            "<p>Cloud body</p>",
            "Cloud body",
        )

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.get_page_by_title.return_value = _cloud_v2_page(
                title="Example Page"
            )
            mock_v2_adapter.get_page_emoji.return_value = None
            mixin.confluence.get_page_properties.return_value = {"results": []}

            result = mixin.get_page_by_title("PROJ", "Example Page")

            mock_v2_adapter.get_page_by_title.assert_called_once_with(
                "PROJ", "Example Page"
            )
            mixin.confluence.get_page_by_title.assert_not_called()
            assert result is not None
            assert result.title == "Example Page"
            assert result.content == "Cloud body"

    @pytest.mark.parametrize(
        "mixin_fixture",
        ["cloud_basic_pages_mixin", "cloud_oauth_pages_mixin"],
    )
    def test_get_page_by_title_not_found(self, mixin_fixture, request):
        """Cloud title lookup returns None when v2 finds no page."""
        mixin = request.getfixturevalue(mixin_fixture)

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.get_page_by_title.return_value = None

            result = mixin.get_page_by_title("PROJ", "Missing Page")

            assert result is None
            mixin.confluence.get_page_by_title.assert_not_called()

    @pytest.mark.parametrize(
        "mixin_fixture",
        ["cloud_basic_pages_mixin", "cloud_oauth_pages_mixin"],
    )
    def test_get_page_history_uses_v2(self, mixin_fixture, request):
        """Cloud history reads use the v2 version endpoint."""
        mixin = request.getfixturevalue(mixin_fixture)
        mixin.preprocessor.process_html_content.return_value = (
            "<p>Old body</p>",
            "Old body",
        )

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.get_page_by_version.return_value = _cloud_v2_page(
                body="<p>Old body</p>", version=2
            )
            mock_v2_adapter.get_page_emoji.return_value = None
            mixin.confluence.get_page_properties.return_value = {"results": []}

            result = mixin.get_page_history("987654321", 2)

            mock_v2_adapter.get_page_by_version.assert_called_once_with(
                page_id="987654321",
                version=2,
                expand="body.storage,version,space,children.attachment,history",
            )
            mixin.confluence.get_page_by_id.assert_not_called()
            assert result.version.number == 2
            assert result.content == "Old body"

    def test_oauth_adapter_uses_gateway_base_url(self, cloud_oauth_pages_mixin):
        """Cloud OAuth builds the v2 adapter against the gateway URL."""
        mixin = cloud_oauth_pages_mixin
        mixin.confluence.url = "https://api.atlassian.com/ex/confluence/test-cloud-id"
        mixin.preprocessor.process_html_content.return_value = (
            "<p>Cloud body</p>",
            "Cloud body",
        )

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            mock_v2_adapter = MagicMock()
            mock_v2_adapter_class.return_value = mock_v2_adapter
            mock_v2_adapter.get_page.return_value = _cloud_v2_page()
            mock_v2_adapter.get_page_emoji.return_value = None
            mixin.confluence.get_page_properties.return_value = {"results": []}

            mixin.get_page_content("987654321")

            mock_v2_adapter_class.assert_called_with(
                session=mixin.confluence._session,
                base_url="https://api.atlassian.com/ex/confluence/test-cloud-id",
            )


class TestPagesServerReads:
    """Server/DC page reads stay on the v1 content API."""

    @pytest.fixture
    def server_pages_mixin(self, confluence_client):
        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceClient.__init__"
        ) as mock_init:
            mock_init.return_value = None
            mixin = PagesMixin()
            mixin.confluence = confluence_client.confluence
            mixin.config = confluence_client.config
            mixin.preprocessor = confluence_client.preprocessor
            mixin.config.url = "https://confluence.example.com"
            mixin.config.auth_type = "pat"
            mixin.config.personal_token = "test_pat"
            return mixin

    def test_get_page_content_uses_v1(self, server_pages_mixin):
        mixin = server_pages_mixin
        mixin.preprocessor.process_html_content.return_value = (
            "<p>Processed HTML</p>",
            "Processed Markdown",
        )

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            result = mixin.get_page_content("987654321")

            mock_v2_adapter_class.assert_not_called()
            mixin.confluence.get_page_by_id.assert_called_once_with(
                page_id="987654321",
                expand="body.storage,version,space,children.attachment,history",
            )
            assert isinstance(result, ConfluencePage)

    def test_get_page_by_title_uses_v1(self, server_pages_mixin):
        mixin = server_pages_mixin
        mixin.confluence.get_page_by_title.return_value = {
            "id": "987654321",
            "title": "Example Page",
            "space": {"key": "DEMO"},
            "body": {"storage": {"value": "<p>Example content</p>"}},
            "version": {"number": 1},
        }
        mixin.preprocessor.process_html_content.return_value = (
            "<p>Processed HTML</p>",
            "Processed Markdown",
        )

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            result = mixin.get_page_by_title("DEMO", "Example Page")

            mock_v2_adapter_class.assert_not_called()
            mixin.confluence.get_page_by_title.assert_called_once_with(
                "DEMO", "Example Page", expand="body.storage,version"
            )
            assert result is not None
            assert result.id == "987654321"

    def test_get_page_history_uses_v1(self, server_pages_mixin):
        mixin = server_pages_mixin
        mixin.confluence.get_page_by_id.return_value = {
            "id": "987654321",
            "title": "Example Page",
            "space": {"key": "DEMO"},
            "body": {"storage": {"value": "<p>Old content</p>"}},
            "version": {"number": 2},
            "children": {"attachment": {"results": []}},
        }
        mixin.preprocessor.process_html_content.return_value = (
            "<p>Old content</p>",
            "Old content",
        )
        mixin.confluence.get_page_properties.return_value = {"results": []}

        with patch(
            "mcp_atlassian.confluence.pages.ConfluenceV2Adapter"
        ) as mock_v2_adapter_class:
            result = mixin.get_page_history("987654321", 2)

            mock_v2_adapter_class.assert_not_called()
            mixin.confluence.get_page_by_id.assert_called_once_with(
                page_id="987654321",
                status="historical",
                version=2,
                expand="body.storage,version,space,children.attachment,history",
            )
            assert result.version.number == 2
            assert result.content == "Old content"
