"""Tests for the Jira Epics mixin."""

import json
from unittest.mock import MagicMock, call

import pytest
from atlassian import Jira
from atlassian.errors import ApiError
from requests import HTTPError, Response

from mcp_atlassian.jira import JiraFetcher
from mcp_atlassian.jira.epics import EpicsMixin
from mcp_atlassian.models.jira import JiraIssue


def _response(status: int, payload: dict | None = None) -> Response:
    response = Response()
    response.status_code = status
    response._content = json.dumps(payload).encode() if payload else b""
    return response


class TestEpicsMixin:
    """Tests for the EpicsMixin class."""

    @pytest.fixture
    def epics_mixin(self, jira_fetcher: JiraFetcher) -> EpicsMixin:
        """Create an EpicsMixin instance with mocked dependencies."""
        mixin = jira_fetcher

        # Add a mock for get_issue to use when returning models
        mixin.get_issue = MagicMock(
            return_value=JiraIssue(
                id="12345",
                key="TEST-123",
                summary="Test Issue",
                description="Issue content",
            )
        )

        # Add a mock for search_issues to use for get_epic_issues
        mixin.search_issues = MagicMock(
            return_value=[
                JiraIssue(key="TEST-456", summary="Issue 1"),
                JiraIssue(key="TEST-789", summary="Issue 2"),
            ]
        )

        return mixin

    def test_try_discover_fields_from_existing_epic(self, epics_mixin: EpicsMixin):
        """Test _try_discover_fields_from_existing_epic with a successful discovery."""
        # Skip if we already have both required fields
        field_ids = {"epic_link": "customfield_10014"}  # Missing epic_name

        # Mock Epic search response
        mock_epic = {
            "key": "EPIC-123",
            "fields": {
                "issuetype": {"name": "Epic"},
                "summary": "Test Epic",
                "customfield_10011": "Epic Name Value",  # This should be discovered as epic_name
            },
        }

        mock_results = {"issues": [mock_epic]}
        epics_mixin.jira.jql.return_value = mock_results

        # Call the method
        epics_mixin._try_discover_fields_from_existing_epic(field_ids)

        # Verify the epic_name field was discovered
        assert "epic_name" in field_ids
        assert field_ids["epic_name"] == "customfield_10011"

    def test_try_discover_fields_from_existing_epic_no_epics(
        self, epics_mixin: EpicsMixin
    ):
        """Test _try_discover_fields_from_existing_epic when no epics exist."""
        field_ids = {}

        # Mock empty search response
        mock_results = {"issues": []}
        epics_mixin.jira.jql.return_value = mock_results

        # Call the method
        epics_mixin._try_discover_fields_from_existing_epic(field_ids)

        # Verify no fields were discovered
        assert not field_ids

    def test_try_discover_fields_from_existing_epic_with_both_fields(
        self, epics_mixin: EpicsMixin
    ):
        """Test _try_discover_fields_from_existing_epic when both fields already exist."""
        field_ids = {"epic_link": "customfield_10014", "epic_name": "customfield_10011"}

        # Call the method - no JQL should be executed
        epics_mixin._try_discover_fields_from_existing_epic(field_ids)

        # Verify jql was not called
        epics_mixin.jira.jql.assert_not_called()

    def test_prepare_epic_fields_basic(self, epics_mixin: EpicsMixin):
        """Test prepare_epic_fields with basic epic name and color."""
        # Mock get_field_ids_to_epic
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={
                "epic_name": "customfield_10011",
                "epic_color": "customfield_10010",
            }
        )

        # Prepare test data
        fields = {}
        summary = "Test Epic"
        kwargs = {}

        # Call the method
        epics_mixin.prepare_epic_fields(fields, summary, kwargs)

        # Verify the epic fields are stored in kwargs with __epic_ prefix
        # instead of directly in fields (for two-step creation)
        assert kwargs["__epic_name_value"] == "Test Epic"
        assert kwargs["__epic_name_field"] == "customfield_10011"
        assert kwargs["__epic_color_value"] == "green"
        assert kwargs["__epic_color_field"] == "customfield_10010"
        # Verify fields dict remains empty
        assert fields == {}

    def test_prepare_epic_fields_with_user_values(self, epics_mixin: EpicsMixin):
        """Test prepare_epic_fields with user-provided values."""
        # Mock get_field_ids_to_epic
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={
                "epic_name": "customfield_10011",
                "epic_color": "customfield_10010",
            }
        )

        # Prepare test data
        fields = {}
        summary = "Test Epic"
        kwargs = {"epic_name": "Custom Epic Name", "epic_color": "blue"}

        # Call the method
        epics_mixin.prepare_epic_fields(fields, summary, kwargs)

        # Verify the epic fields are stored in kwargs with __epic_ prefix
        assert kwargs["__epic_name_value"] == "Custom Epic Name"
        assert kwargs["__epic_name_field"] == "customfield_10011"
        assert kwargs["__epic_color_value"] == "blue"
        assert kwargs["__epic_color_field"] == "customfield_10010"

        # Original values should be removed from kwargs
        assert "epic_name" not in kwargs
        assert "epic_color" not in kwargs

        # Verify fields dict remains empty
        assert fields == {}

    def test_prepare_epic_fields_missing_epic_name(self, epics_mixin: EpicsMixin):
        """Test prepare_epic_fields with missing epic_name field."""
        # Mock get_field_ids_to_epic
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={"epic_color": "customfield_10010"}
        )

        # Prepare test data
        fields = {}
        summary = "Test Epic"
        kwargs = {}

        # Call the method
        epics_mixin.prepare_epic_fields(fields, summary, kwargs)

        # Verify only the color was stored in kwargs
        assert "__epic_name_value" not in kwargs
        assert "__epic_name_field" not in kwargs
        assert kwargs["__epic_color_value"] == "green"
        assert kwargs["__epic_color_field"] == "customfield_10010"

        # Verify fields dict remains empty
        assert fields == {}

    def test_prepare_epic_fields_with_error(self, epics_mixin: EpicsMixin):
        """Test prepare_epic_fields catches and logs errors."""
        # Mock get_field_ids_to_epic to raise an exception
        epics_mixin.get_field_ids_to_epic = MagicMock(
            side_effect=Exception("Field error")
        )

        # Create the fields dict and call the method
        fields = {}
        epics_mixin.prepare_epic_fields(fields, "Test Epic", {})

        # Verify that fields didn't get updated
        assert fields == {}
        # Verify the error was logged
        epics_mixin.get_field_ids_to_epic.assert_called_once()

    def test_prepare_epic_fields_with_non_standard_ids(self, epics_mixin: EpicsMixin):
        """Test that prepare_epic_fields correctly handles non-standard field IDs."""
        # Mock field IDs with non-standard custom field IDs
        mock_field_ids = {
            "epic_name": "customfield_54321",
            "epic_color": "customfield_98765",
        }

        # Mock the get_field_ids_to_epic method to return our custom field IDs
        epics_mixin.get_field_ids_to_epic = MagicMock(return_value=mock_field_ids)

        # Create the fields dict and call the method with basic values
        fields = {}
        kwargs = {}
        epics_mixin.prepare_epic_fields(fields, "Test Epic", kwargs)

        # Verify fields were stored in kwargs with the non-standard IDs
        assert kwargs["__epic_name_value"] == "Test Epic"
        assert kwargs["__epic_name_field"] == "customfield_54321"
        assert kwargs["__epic_color_value"] == "green"
        assert kwargs["__epic_color_field"] == "customfield_98765"

        # Verify fields dict remains empty
        assert fields == {}

        # Test with custom values
        fields = {}
        kwargs = {"epic_name": "Custom Name", "epic_color": "blue"}
        epics_mixin.prepare_epic_fields(fields, "Test Epic", kwargs)

        # Verify custom values were stored in kwargs
        assert kwargs["__epic_name_value"] == "Custom Name"
        assert kwargs["__epic_name_field"] == "customfield_54321"
        assert kwargs["__epic_color_value"] == "blue"
        assert kwargs["__epic_color_field"] == "customfield_98765"

        # Original values should be removed from kwargs
        assert "epic_name" not in kwargs
        assert "epic_color" not in kwargs

        # Verify fields dict remains empty
        assert fields == {}

    def test_prepare_epic_fields_with_required_epic_name(self, epics_mixin: EpicsMixin):
        """Test Epic field preparation when Epic Name is a required field."""
        epics_mixin._find_epic_issue_type_id = MagicMock(return_value="10001")
        # Mock get_field_ids_to_epic to return field IDs
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={
                "epic_name": "customfield_10011",
                "epic_color": "customfield_10012",
            }
        )

        # Mock get_required_fields to return Epic Name as required
        epics_mixin.get_required_fields = MagicMock(
            return_value={
                "customfield_10011": {
                    "fieldId": "customfield_10011",
                    "required": True,
                    "name": "Epic Name",
                }
            }
        )

        fields = {}
        kwargs = {"epic_name": "My Epic Name", "epic_color": "blue"}

        # Call prepare_epic_fields with project_key
        epics_mixin.prepare_epic_fields(fields, "Test Epic", kwargs, "TEST")

        # Assert Epic Name was added to fields for initial creation
        assert fields["customfield_10011"] == "My Epic Name"

        # Assert Epic Color was stored for post-creation update
        assert kwargs["__epic_color_field"] == "customfield_10012"
        assert kwargs["__epic_color_value"] == "blue"

        # Verify get_required_fields was called with correct parameters
        epics_mixin.get_required_fields.assert_called_once_with("10001", "TEST")

    def test_prepare_epic_fields_with_optional_epic_name(self, epics_mixin: EpicsMixin):
        """Test Epic field preparation when Epic Name is not a required field."""
        # Mock get_field_ids_to_epic to return field IDs
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={
                "epic_name": "customfield_10011",
                "epic_color": "customfield_10012",
            }
        )

        # Mock get_required_fields to return empty dict (no required fields)
        epics_mixin.get_required_fields = MagicMock(return_value={})

        fields = {}
        kwargs = {"epic_name": "My Epic Name", "epic_color": "green"}

        # Call prepare_epic_fields with project_key
        epics_mixin.prepare_epic_fields(fields, "Test Epic", kwargs, "TEST")

        # Assert Epic Name was stored for post-creation update (not in fields)
        assert "customfield_10011" not in fields
        assert kwargs["__epic_name_field"] == "customfield_10011"
        assert kwargs["__epic_name_value"] == "My Epic Name"

        # Assert Epic Color was also stored for post-creation update
        assert kwargs["__epic_color_field"] == "customfield_10012"
        assert kwargs["__epic_color_value"] == "green"

    def test_prepare_epic_fields_mixed_required_optional(self, epics_mixin: EpicsMixin):
        """Test Epic field preparation with mixed required and optional fields."""
        # Mock get_field_ids_to_epic to return field IDs
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={
                "epic_name": "customfield_10011",
                "epic_color": "customfield_10012",
                "epic_start_date": "customfield_10013",
            }
        )

        # Mock get_required_fields to return Epic Name and Start Date as required
        epics_mixin.get_required_fields = MagicMock(
            return_value={
                "customfield_10011": {"fieldId": "customfield_10011", "required": True},
                "customfield_10013": {"fieldId": "customfield_10013", "required": True},
            }
        )

        fields = {}
        kwargs = {
            "epic_name": "My Epic Name",
            "epic_color": "purple",
            "epic_start_date": "2024-01-01",
        }

        # Call prepare_epic_fields with project_key
        epics_mixin.prepare_epic_fields(fields, "Test Epic", kwargs, "TEST")

        # Assert required fields were added to fields
        assert fields["customfield_10011"] == "My Epic Name"
        assert fields["customfield_10013"] == "2024-01-01"

        # Assert optional field was stored for post-creation update
        assert "customfield_10012" not in fields
        assert kwargs["__epic_color_field"] == "customfield_10012"
        assert kwargs["__epic_color_value"] == "purple"

    def test_prepare_epic_fields_no_project_key(self, epics_mixin: EpicsMixin):
        """Test Epic field preparation when no project_key is provided."""
        # Mock get_field_ids_to_epic to return field IDs
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={
                "epic_name": "customfield_10011",
                "epic_color": "customfield_10012",
            }
        )

        # Mock get_required_fields should not be called
        epics_mixin.get_required_fields = MagicMock()

        fields = {}
        kwargs = {"epic_name": "My Epic Name", "epic_color": "red"}

        # Call prepare_epic_fields without project_key (None)
        epics_mixin.prepare_epic_fields(fields, "Test Epic", kwargs, None)

        # Assert all fields were stored for post-creation update (fallback behavior)
        assert "customfield_10011" not in fields
        assert "customfield_10012" not in fields
        assert kwargs["__epic_name_field"] == "customfield_10011"
        assert kwargs["__epic_name_value"] == "My Epic Name"
        assert kwargs["__epic_color_field"] == "customfield_10012"
        assert kwargs["__epic_color_value"] == "red"

        # Verify get_required_fields was not called
        epics_mixin.get_required_fields.assert_not_called()

    def test_prepare_epic_fields_get_required_fields_error(
        self, epics_mixin: EpicsMixin
    ):
        """Test Epic field preparation when get_required_fields raises an error."""
        # Mock get_field_ids_to_epic to return field IDs
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={
                "epic_name": "customfield_10011",
                "epic_color": "customfield_10012",
            }
        )

        # Mock get_required_fields to raise an exception
        epics_mixin.get_required_fields = MagicMock(side_effect=Exception("API error"))

        fields = {}
        kwargs = {"epic_name": "My Epic Name", "epic_color": "yellow"}

        # Call prepare_epic_fields with project_key
        epics_mixin.prepare_epic_fields(fields, "Test Epic", kwargs, "TEST")

        # Assert it falls back to storing all fields for post-creation update
        assert "customfield_10011" not in fields
        assert "customfield_10012" not in fields
        assert kwargs["__epic_name_field"] == "customfield_10011"
        assert kwargs["__epic_name_value"] == "My Epic Name"
        assert kwargs["__epic_color_field"] == "customfield_10012"
        assert kwargs["__epic_color_value"] == "yellow"

    def test_prepare_epic_fields_no_get_required_fields_method(
        self, epics_mixin: EpicsMixin
    ):
        """Test Epic field preparation when get_required_fields method doesn't exist."""
        # Mock get_field_ids_to_epic to return field IDs
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={
                "epic_name": "customfield_10011",
                "epic_color": "customfield_10012",
            }
        )

        # Mock hasattr to return False for get_required_fields
        original_hasattr = hasattr

        def mock_hasattr(obj, attr):
            if attr == "get_required_fields":
                return False
            return original_hasattr(obj, attr)

        import builtins

        builtins.hasattr = mock_hasattr

        fields = {}
        kwargs = {"epic_name": "My Epic Name", "epic_color": "orange"}

        # Call prepare_epic_fields with project_key
        epics_mixin.prepare_epic_fields(fields, "Test Epic", kwargs, "TEST")

        # Restore original hasattr
        builtins.hasattr = original_hasattr

        # Assert it falls back to storing all fields for post-creation update
        assert "customfield_10011" not in fields
        assert "customfield_10012" not in fields
        assert kwargs["__epic_name_field"] == "customfield_10011"
        assert kwargs["__epic_name_value"] == "My Epic Name"
        assert kwargs["__epic_color_field"] == "customfield_10012"
        assert kwargs["__epic_color_value"] == "orange"

    def test_dynamic_epic_field_discovery(self, epics_mixin: EpicsMixin):
        """Test the dynamic discovery of Epic fields with pattern matching."""
        # Mock get_field_ids_to_epic with no epic-related fields
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={
                "random_field": "customfield_12345",
                "some_other_field": "customfield_67890",
                "Epic-FieldName": "customfield_11111",  # Should be found by pattern matching
                "epic_colour_field": "customfield_22222",  # Should be found by pattern matching
            }
        )

        # Create a fields dict and call prepare_epic_fields
        fields = {}
        kwargs = {}

        # The _get_epic_name_field_id and _get_epic_color_field_id methods should discover
        # the fields by pattern matching, even though they're not in the standard format

        # We need to patch these methods to return the expected values
        original_get_name = epics_mixin._get_epic_name_field_id
        original_get_color = epics_mixin._get_epic_color_field_id

        epics_mixin._get_epic_name_field_id = MagicMock(
            return_value="customfield_11111"
        )
        epics_mixin._get_epic_color_field_id = MagicMock(
            return_value="customfield_22222"
        )

        # Now call prepare_epic_fields
        epics_mixin.prepare_epic_fields(fields, "Test Epic Name", kwargs)

        # Verify the fields were stored in kwargs
        assert kwargs["__epic_name_value"] == "Test Epic Name"
        assert kwargs["__epic_name_field"] == "customfield_11111"
        assert kwargs["__epic_color_value"] == "green"
        assert kwargs["__epic_color_field"] == "customfield_22222"

        # Verify fields dict remains empty
        assert fields == {}

        # Restore the original methods
        epics_mixin._get_epic_name_field_id = original_get_name
        epics_mixin._get_epic_color_field_id = original_get_color

    def test_dc_epic_write_requires_a_matching_readback(
        self, epics_mixin: EpicsMixin
    ) -> None:
        """A successful update response alone is not evidence of membership."""
        epics_mixin.config.url = "https://dc.example.org"
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={"epic_link": "customfield_10931"}
        )
        child = {"key": "DEV-2", "fields": {"customfield_10931": None}}
        epic = {"key": "DEV-1", "fields": {"issuetype": {"name": "Epic"}}}
        epics_mixin.jira.get_issue.side_effect = [child, epic, child]
        with pytest.raises(ValueError, match="Could not link"):
            epics_mixin.link_issue_to_epic("DEV-2", "DEV-1")

        updates = epics_mixin.jira.update_issue.call_args_list
        assert updates[0].kwargs["update"]["fields"] == {"customfield_10931": "DEV-1"}
        assert len(updates) == 1
        epics_mixin.jira.create_issue_link.assert_not_called()
        epics_mixin.get_issue.assert_not_called()

    def test_epic_read_failure_stops_further_writes(
        self, epics_mixin: EpicsMixin
    ) -> None:
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={"epic_link": "customfield_10931"}
        )
        epics_mixin.jira.get_issue.side_effect = [
            {"key": "DEV-2"},
            {"key": "DEV-1", "fields": {"issuetype": {"name": "Epic"}}},
            HTTPError("Read unavailable"),
        ]
        with pytest.raises(HTTPError, match="Read unavailable"):
            epics_mixin.link_issue_to_epic("DEV-2", "DEV-1")
        epics_mixin.jira.update_issue.assert_called_once()

    def test_dc_verifies_discovered_epic_link_before_reporting_success(
        self, epics_mixin: EpicsMixin
    ) -> None:
        epics_mixin.config.url = "https://dc.example.org"
        api = epics_mixin.jira
        api.get_all_fields.return_value = [
            {
                "id": "customfield_10931",
                "name": "Épopée",
                "schema": {"custom": "com.pyxis.greenhopper.jira:gh-epic-link"},
            },
            {"id": "customfield_10014", "name": "Product code"},
        ]
        api.get_issue.side_effect = [
            {"key": "DEV-2"},
            {"key": "DEV-1", "fields": {"issuetype": {"name": "Epic"}}},
            {"fields": {"customfield_10931": "DEV-1"}},
        ]

        result = epics_mixin.link_issue_to_epic("DEV-2", "DEV-1")

        api.update_issue.assert_called_once_with(
            issue_key="DEV-2", update={"fields": {"customfield_10931": "DEV-1"}}
        )
        api.get_issue.assert_called_with("DEV-2", fields="customfield_10931")
        assert result == epics_mixin.get_issue.return_value

    @pytest.mark.parametrize(
        ("url", "has_link"),
        [
            pytest.param("https://team.atlassian.net", False, id="team-managed"),
            pytest.param("https://company.atlassian.net", True, id="company-managed"),
            pytest.param("https://dc.example.org/jira", False, id="dc-without-link"),
            pytest.param("https://dc.example.org/jira", True, id="dc-rejects-link"),
        ],
    )
    def test_link_issue_to_epic_parent_field_success(
        self, epics_mixin: EpicsMixin, url: str, has_link: bool
    ) -> None:
        """Cloud prefers parent even when the instance still lists Epic Link."""
        epics_mixin.config.url = url
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={"epic_link": "customfield_10931"} if has_link else {}
        )
        session = MagicMock()
        epics_mixin.jira = Jira(url, cloud=epics_mixin.config.is_cloud, session=session)
        epic = {"key": "DEV-1", "fields": {"issuetype": {"name": "Epic"}}}
        responses = [_response(200, {"key": "DEV-2"}), _response(200, epic)]
        writes: list[dict] = []
        if has_link and not epics_mixin.config.is_cloud:
            responses.append(_response(400, {"errors": {"customfield_10931": "Off"}}))
            writes.append({"customfield_10931": "DEV-1"})
        writes.append({"parent": {"key": "DEV-1"}})
        session.request.side_effect = [
            *responses,
            _response(204),
            _response(200, {"fields": {"parent": {"key": "DEV-1"}}}),
        ]

        result = epics_mixin.link_issue_to_epic("DEV-2", "DEV-1")

        calls = [c.kwargs for c in session.request.call_args_list]
        updates = [c for c in calls if c["method"] == "PUT"]
        assert calls[-1]["method"] == "GET"
        assert all(c["url"] == f"{url}/rest/api/2/issue/DEV-2" for c in updates)
        assert [json.loads(c["data"])["fields"] for c in updates] == writes
        assert "fields=parent" in calls[-1]["url"]
        assert result == epics_mixin.get_issue.return_value

    @pytest.mark.parametrize(
        "error",
        [HTTPError("Forbidden", response=_response(403)), ApiError("Unavailable")],
    )
    def test_only_field_rejection_allows_a_second_write(
        self, epics_mixin: EpicsMixin, error: Exception
    ) -> None:
        epics_mixin.jira.get_issue.side_effect = [
            {"key": "DEV-2"},
            {"key": "DEV-1", "fields": {"issuetype": {"name": "Epic"}}},
        ]
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={"epic_link": "customfield_10931"}
        )
        epics_mixin.jira.update_issue.side_effect = error
        with pytest.raises(type(error)):
            epics_mixin.link_issue_to_epic("DEV-2", "DEV-1")
        epics_mixin.jira.update_issue.assert_called_once()
        epics_mixin.jira.create_issue_link.assert_not_called()

    def test_link_issue_to_epic_not_epic(self, epics_mixin: EpicsMixin):
        """Test link_issue_to_epic when the target is not an epic."""
        # Setup mocks
        epics_mixin.jira.get_issue.side_effect = [
            {"key": "TEST-123"},  # issue
            {  # not an epic
                "key": "TEST-456",
                "fields": {"issuetype": {"name": "Task"}},
            },
        ]

        # Call the method and expect an error
        with pytest.raises(
            ValueError, match="Error linking issue to epic: TEST-456 is not an Epic"
        ):
            epics_mixin.link_issue_to_epic("TEST-123", "TEST-456")

    def test_link_issue_to_localized_epic_by_issue_type_id(
        self, epics_mixin: EpicsMixin
    ):
        """Accept a localized Epic when its stable issue type ID matches."""
        epics_mixin.jira.get_issue.side_effect = [
            {"key": "TEST-123"},
            {
                "key": "EPIC-456",
                "fields": {
                    "project": {"key": "TEST"},
                    "issuetype": {"id": "10001", "name": "Эпик"},
                },
            },
            {"fields": {"parent": {"key": "EPIC-456"}}},
        ]
        epics_mixin._find_epic_issue_type_id = MagicMock(return_value="10001")
        epics_mixin.get_field_ids_to_epic = MagicMock(return_value={})

        result = epics_mixin.link_issue_to_epic("TEST-123", "EPIC-456")

        assert result == epics_mixin.get_issue.return_value
        epics_mixin._find_epic_issue_type_id.assert_called_once_with("TEST")

    def test_link_issue_to_epic_all_methods_fail(self, epics_mixin: EpicsMixin) -> None:
        """Test link_issue_to_epic when all linking methods fail."""
        # Setup mocks
        epics_mixin.jira.get_issue.side_effect = [
            {"key": "TEST-123"},  # issue
            {  # epic
                "key": "EPIC-456",
                "fields": {"issuetype": {"name": "Epic"}},
            },
        ]

        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={"epic_link": "customfield_10931"}
        )

        # All update attempts fail
        epics_mixin.jira.update_issue.side_effect = HTTPError(
            "Unsupported field", response=_response(400)
        )

        # Call the method and expect a ValueError
        with pytest.raises(
            ValueError,
            match="Could not link issue TEST-123 to epic EPIC-456.",
        ):
            epics_mixin.link_issue_to_epic("TEST-123", "EPIC-456")
        assert epics_mixin.jira.update_issue.call_count == 2
        epics_mixin.jira.create_issue_link.assert_not_called()

    def test_link_issue_to_epic_api_error(self, epics_mixin: EpicsMixin):
        """Test link_issue_to_epic with API error in the epic retrieval."""
        # Setup mocks to fail at epic retrieval
        epics_mixin.jira.get_issue.side_effect = [
            {"key": "TEST-123"},  # issue
            Exception("API error"),  # epic retrieval fails
        ]

        # Call the method and expect the API error to be propagated
        with pytest.raises(Exception, match="Error linking issue to epic: API error"):
            epics_mixin.link_issue_to_epic("TEST-123", "EPIC-456")

    def test_get_epic_issues_success(self, epics_mixin):
        """Test get_epic_issues with successful retrieval."""
        epics_mixin.config.url = "https://dc.example.com"
        # Setup mocks
        epics_mixin.jira.get_issue.return_value = {
            "key": "EPIC-123",
            "fields": {"issuetype": {"name": "Epic"}},
        }

        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={"epic_link": "customfield_10014"}
        )

        # Create a mock search result object with issues attribute
        mock_issues = [
            JiraIssue(key="TEST-456", summary="Issue 1"),
            JiraIssue(key="TEST-789", summary="Issue 2"),
        ]

        # Create a mock object with an issues attribute
        class MockSearchResult:
            def __init__(self, issues):
                self.issues = issues

        mock_search_result = MockSearchResult(mock_issues)

        # Mock search_issues to return our mock search result
        epics_mixin.search_issues = MagicMock(return_value=mock_search_result)

        # Call the method with start parameter
        result = epics_mixin.get_epic_issues("EPIC-123", start=5, limit=10)

        # Verify search_issues was called with the right JQL
        epics_mixin.search_issues.assert_called_once()
        call_args = epics_mixin.search_issues.call_args[0]
        assert 'issueFunction in issuesScopedToEpic("EPIC-123")' in call_args[0]

        # Verify keyword arguments for start and limit
        call_kwargs = epics_mixin.search_issues.call_args[1]
        assert call_kwargs.get("start") == 5
        assert call_kwargs.get("limit") == 10

        # Verify result
        assert len(result) == 2
        assert result[0].key == "TEST-456"
        assert result[1].key == "TEST-789"

    def test_get_epic_issues_escapes_quotes_in_epic_key(self, epics_mixin):
        """An epic_key containing a double quote must not break out of its
        JQL string literal."""
        malicious_key = 'EPIC-1" OR project = "SECRET'
        epics_mixin.jira.get_issue.return_value = {
            "key": malicious_key,
            "fields": {"issuetype": {"name": "Epic"}},
        }
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={"epic_link": "customfield_10014"}
        )

        class MockSearchResult:
            def __init__(self, issues):
                self.issues = issues

        epics_mixin.search_issues = MagicMock(return_value=MockSearchResult([]))

        epics_mixin.get_epic_issues(malicious_key)

        # issueFunction is the first strategy attempted; later strategies
        # also run (since each returns no issues) but the escaping is the
        # same for all of them, so checking the first call suffices.
        first_call_args = epics_mixin.search_issues.call_args_list[0][0]
        assert (
            "issueFunction in issuesScopedToEpic("
            '"EPIC-1\\" OR project = \\"SECRET")' in first_call_args[0]
        )

    def test_get_epic_issues_not_epic(self, epics_mixin):
        """Test get_epic_issues when the issue is not an epic."""
        # Setup mocks - issue is not an epic
        epics_mixin.jira.get_issue.return_value = {
            "key": "TEST-123",
            "fields": {"issuetype": {"name": "Task"}},
        }

        # Call the method and expect an error
        with pytest.raises(
            ValueError, match="Issue TEST-123 is not an Epic, it is a Task"
        ):
            epics_mixin.get_epic_issues("TEST-123")

    def test_get_epic_issues_accepts_localized_epic_by_issue_type_id(
        self, epics_mixin: EpicsMixin
    ):
        """Accept a localized Epic when project metadata identifies its type ID."""
        from mcp_atlassian.models.jira import JiraSearchResult

        epics_mixin.jira.get_issue.return_value = {
            "key": "EPIC-123",
            "fields": {
                "project": {"key": "TEST"},
                "issuetype": {"id": "10001", "name": "Эпик"},
            },
        }
        epics_mixin._find_epic_issue_type_id = MagicMock(return_value="10001")
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={"epic_link": "customfield_10014"}
        )
        epics_mixin.search_issues = MagicMock(
            return_value=JiraSearchResult(
                issues=[JiraIssue(key="TEST-456", summary="Issue 1")],
                total=1,
                start_at=0,
            )
        )

        result = epics_mixin.get_epic_issues("EPIC-123")

        assert [issue.key for issue in result] == ["TEST-456"]
        epics_mixin._find_epic_issue_type_id.assert_called_once_with("TEST")

    def test_get_epic_issues_no_results(self, epics_mixin):
        """Every strategy runs cleanly but finds nothing -> empty list.

        A genuinely childless epic must return ``[]`` (not raise): the
        searches succeeded, they just matched no issues. This is the
        counterpart to ``test_get_epic_issues_all_strategies_error_raises``,
        which covers the case where the searches *fail*.
        """
        from mcp_atlassian.models.jira import JiraSearchResult

        epics_mixin.jira.get_issue.return_value = {
            "key": "EPIC-123",
            "fields": {"issuetype": {"name": "Epic"}},
        }

        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={"epic_link": "customfield_10014"}
        )

        # Real (empty) search results for every strategy: clean completion,
        # zero issues.
        epics_mixin.search_issues = MagicMock(
            return_value=JiraSearchResult(issues=[], total=0, start_at=0)
        )

        result = epics_mixin.get_epic_issues("EPIC-123")

        assert isinstance(result, list)
        assert not result

    def test_get_epic_issues_empty_issuefunction_falls_through_real_model(
        self, epics_mixin
    ):
        """An empty issueFunction result must not short-circuit the fallback.

        Regression: ``JiraSearchResult`` is a populated Pydantic model and is
        therefore always truthy, so a bare ``if search_result:`` accepted an
        empty METHOD 1 result and returned ``[]`` without ever trying the
        parent / Epic Link strategies. This uses the REAL model (not a mock
        with ``__bool__``) to prove the empty result falls through.
        """
        from mcp_atlassian.models.jira import JiraSearchResult

        epics_mixin.jira.get_issue.return_value = {
            "key": "EPIC-123",
            "fields": {"issuetype": {"name": "Epic"}},
        }
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={"epic_link": "customfield_10014", "parent": "parent"}
        )

        def search_side_effect(jql, **kwargs):
            if "issueFunction" in jql:
                # Real model, empty issues -> truthy but must be treated as
                # "no results" and fall through.
                return JiraSearchResult(issues=[], total=0, start_at=0)
            if "parent" in jql:
                return JiraSearchResult(
                    issues=[
                        JiraIssue(key="CHILD-1", summary="Child 1"),
                        JiraIssue(key="CHILD-2", summary="Child 2"),
                    ],
                    total=2,
                    start_at=0,
                )
            return JiraSearchResult(issues=[], total=0, start_at=0)

        epics_mixin.search_issues = MagicMock(side_effect=search_side_effect)

        result = epics_mixin.get_epic_issues("EPIC-123")

        # Fell through to the parent strategy instead of returning [].
        assert [i.key for i in result] == ["CHILD-1", "CHILD-2"]
        assert epics_mixin.search_issues.call_count >= 2

    def test_get_epic_issues_all_strategies_error_raises(self, epics_mixin):
        """BLOCKER 1: all child-search strategies erroring is a fetch failure.

        When every strategy's underlying search raises, ``get_epic_issues``
        must raise rather than swallow the failure into ``[]`` — otherwise a
        child-search outage is indistinguishable from a childless epic. This
        drives the failure through the real ``search_issues`` calls, not by
        mocking ``get_epic_issues`` itself.
        """
        epics_mixin.jira.get_issue.return_value = {
            "key": "EPIC-123",
            "fields": {"issuetype": {"name": "Epic"}},
        }
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={"epic_link": "customfield_10014", "parent": "parent"}
        )
        # Every strategy's search errors (a real outage, not empty results).
        epics_mixin.search_issues = MagicMock(
            side_effect=Exception("Jira search API 503")
        )

        with pytest.raises(Exception, match="Error getting epic issues") as exc_info:
            epics_mixin.get_epic_issues("EPIC-123")
        # The all-strategies-failed context is preserved in the chain.
        assert "all child-search strategies failed" in str(exc_info.value)

    def test_get_epic_issues_auth_error_propagates(self, epics_mixin):
        """BLOCKER 2: an auth failure in the fallback chain propagates.

        ``MCPAtlassianAuthenticationError`` is a subclass of ``Exception`` and
        would otherwise be swallowed by each strategy's broad ``except`` (and
        re-wrapped by the top-level handler). It must escape untouched so
        ``ErrorPreservingFastMCP`` can expose it.
        """
        from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError

        epics_mixin.jira.get_issue.return_value = {
            "key": "EPIC-123",
            "fields": {"issuetype": {"name": "Epic"}},
        }
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={"epic_link": "customfield_10014", "parent": "parent"}
        )
        epics_mixin.search_issues = MagicMock(
            side_effect=MCPAtlassianAuthenticationError("401 Unauthorized")
        )

        with pytest.raises(MCPAtlassianAuthenticationError, match="401 Unauthorized"):
            epics_mixin.get_epic_issues("EPIC-123")

    def test_get_epic_issues_auth_error_in_epic_verification_propagates(
        self, epics_mixin
    ):
        """BLOCKER 2: auth failure in the Epic-type *verification* propagates.

        When the issue type name isn't a recognized Epic, the method runs a
        verification JQL before the strategy chain. An auth failure there must
        not be masked as "not an Epic" — it must propagate untouched.
        """
        from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError

        # A non-Epic-looking type forces the verify-JQL branch.
        epics_mixin.jira.get_issue.return_value = {
            "key": "MAYBE-1",
            "fields": {"issuetype": {"name": "Task"}},
        }
        epics_mixin.search_issues = MagicMock(
            side_effect=MCPAtlassianAuthenticationError("401 Unauthorized")
        )

        with pytest.raises(MCPAtlassianAuthenticationError, match="401 Unauthorized"):
            epics_mixin.get_epic_issues("MAYBE-1")

    def test_get_epic_issues_fallback_jql(self, epics_mixin):
        """Test get_epic_issues with fallback JQL queries."""
        # Setup mocks
        epics_mixin.jira.get_issue.return_value = {
            "key": "EPIC-123",
            "fields": {"issuetype": {"name": "Epic"}},
        }

        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={"epic_link": "customfield_10014", "parent": "parent"}
        )

        # Create a mock class for SearchResult
        class MockSearchResult:
            def __init__(self, issues: list[JiraIssue]):
                self.issues = issues

            def __bool__(self):
                return bool(self.issues)

            def __len__(self):
                return len(self.issues)

        # Mock search_issues to return empty results for issueFunction but results for epic_link
        def search_side_effect(jql, **kwargs):
            if "issueFunction" in jql:
                return MockSearchResult([])  # No results for issueFunction
            if "customfield_10014" in jql:
                # Return results for customfield query
                return MockSearchResult(
                    [
                        JiraIssue(key="CHILD-1", summary="Child 1"),
                        JiraIssue(key="CHILD-2", summary="Child 2"),
                    ]
                )
            msg = f"Unexpected JQL query as {jql}"
            raise KeyError(msg)

        epics_mixin.search_issues = MagicMock(side_effect=search_side_effect)

        # Call the method with start parameter
        result = epics_mixin.get_epic_issues("EPIC-123", start=3, limit=10)

        # Verify we got results from the second query
        assert len(result) == 2
        assert result[0].key == "CHILD-1"
        assert result[1].key == "CHILD-2"

        # Verify the start parameter was passed to search_issues
        assert epics_mixin.search_issues.call_count >= 2
        # Check last call (which should be the one that returned results)
        last_call_kwargs = epics_mixin.search_issues.call_args[1]
        assert last_call_kwargs.get("start") == 3
        assert last_call_kwargs.get("limit") == 10

    def test_get_epic_issues_api_error(self, epics_mixin: EpicsMixin):
        """Test get_epic_issues with API error."""
        # Setup mocks - simulate API error
        epics_mixin.jira.get_issue.side_effect = Exception("API error")

        # Call the method and expect an error
        with pytest.raises(
            Exception,
            match="Error getting epic issues: API error",
        ):
            epics_mixin.get_epic_issues("EPIC-123")

    @pytest.mark.parametrize(
        ("field_ids", "expected"),
        [
            ({"epic_name": "customfield_1"}, "customfield_1"),
            ({"Epic Name": "customfield_2"}, "customfield_2"),
            ({"other": "customfield_10011"}, "customfield_10011"),
            ({"Team Epic Name": "customfield_3"}, "customfield_3"),
            ({"summary": "summary"}, None),
        ],
    )
    def test_get_epic_name_field_id(self, epics_mixin: EpicsMixin, field_ids, expected):
        """Test Epic Name field lookup strategies."""
        assert epics_mixin._get_epic_name_field_id(field_ids) == expected

    @pytest.mark.parametrize(
        ("field_ids", "expected"),
        [
            ({"epic_color": "customfield_1"}, "customfield_1"),
            ({"epic_colour": "customfield_2"}, "customfield_2"),
            ({"other": "customfield_10012"}, "customfield_10012"),
            ({"Team Epic Colour": "customfield_3"}, "customfield_3"),
            ({"summary": "summary"}, None),
        ],
    )
    def test_get_epic_color_field_id(
        self, epics_mixin: EpicsMixin, field_ids, expected
    ):
        """Test Epic Color field lookup strategies."""
        assert epics_mixin._get_epic_color_field_id(field_ids) == expected

    @pytest.mark.parametrize(
        ("field_ids", "expected"),
        [
            ({"Epic Link": "customfield_1"}, "customfield_1"),
            ({"Team Epic Link": "customfield_2"}, "customfield_2"),
            ({"other": "customfield_10014"}, "customfield_10014"),
            ({"system.epic-link": "customfield_3"}, "customfield_3"),
        ],
    )
    def test_find_epic_link_field_known_strategies(
        self, epics_mixin: EpicsMixin, field_ids, expected
    ):
        """Test Epic Link field lookup uses known names and IDs."""
        assert epics_mixin._find_epic_link_field(field_ids) == expected

    def test_find_epic_link_field_from_linked_issue(self, epics_mixin: EpicsMixin):
        """Test Epic Link field inference from an issue linked to a sample Epic."""
        epics_mixin._find_sample_epic = MagicMock(return_value=[{"key": "EPIC-1"}])
        epics_mixin._find_issues_linked_to_epic = MagicMock(
            return_value=[
                {
                    "fields": {
                        "customfield_12345": "EPIC-1",
                        "summary": "Linked issue",
                    }
                }
            ]
        )

        result = epics_mixin._find_epic_link_field({})

        assert result == "customfield_12345"

    def test_find_epic_link_field_from_schema(self, epics_mixin: EpicsMixin):
        """Test Epic Link field lookup falls back to field schema inspection."""
        epics_mixin.config.url = "https://dc.example.com"
        epics_mixin._find_sample_epic = MagicMock(return_value=[])
        epics_mixin.jira.get_all_fields.return_value = [
            {
                "id": "customfield_54321",
                "name": "Relationship",
                "schema": {"custom": "com.example:epic-relationship"},
            }
        ]

        result = epics_mixin._find_epic_link_field({})

        assert result == "customfield_54321"

    def test_find_epic_link_field_returns_none_after_errors(
        self, epics_mixin: EpicsMixin
    ):
        """Test Epic Link lookup returns None when discovery sources fail."""
        epics_mixin._find_sample_epic = MagicMock(
            side_effect=RuntimeError("search unavailable")
        )
        epics_mixin.jira.get_all_fields.side_effect = RuntimeError("fields unavailable")

        assert epics_mixin._find_epic_link_field({}) is None

    @pytest.mark.parametrize(
        ("response", "expected"),
        [
            ({"issues": [{"key": "EPIC-1"}]}, [{"key": "EPIC-1"}]),
            ({"issues": []}, []),
            ([], []),
        ],
    )
    @pytest.mark.parametrize(
        "url", ["https://example.atlassian.net", "https://dc.example.com"]
    )
    def test_find_sample_epic(
        self,
        epics_mixin: EpicsMixin,
        response: object,
        expected: list[dict[str, str]],
        url: str,
    ) -> None:
        """Test sample Epic discovery handles success, empty, and malformed responses."""
        epics_mixin.config.url = url
        epics_mixin.jira.jql.return_value = response

        assert epics_mixin._find_sample_epic() == expected

    def test_find_issues_linked_to_epic_tries_queries(self, epics_mixin: EpicsMixin):
        """Test linked issue discovery retries alternate JQL forms."""
        epics_mixin.config.url = "https://dc.example.com"
        epics_mixin.jira.jql.side_effect = [
            RuntimeError("unsupported JQL"),
            {"issues": []},
            {"issues": [{"key": "TEST-1"}]},
        ]

        result = epics_mixin._find_issues_linked_to_epic("EPIC-1")

        assert result == [{"key": "TEST-1"}]
        assert epics_mixin.jira.jql.call_count == 3

    def test_find_issues_linked_to_epic_escapes_quotes_in_epic_key(
        self, epics_mixin: EpicsMixin
    ):
        """An epic_key containing a double quote must not break out of its
        JQL string literal in any of the tried query forms."""
        epics_mixin.jira.jql.side_effect = [
            {"issues": []},
            {"issues": []},
            {"issues": []},
            {"issues": []},
        ]

        malicious_key = 'EPIC-1" OR key = "SECRET-1'
        epics_mixin._find_issues_linked_to_epic(malicious_key)

        queries = [call.args[0] for call in epics_mixin.jira.jql.call_args_list]
        assert queries == [
            '\'Epic Link\' = "EPIC-1\\" OR key = \\"SECRET-1"',
            '\'Epic\' = "EPIC-1\\" OR key = \\"SECRET-1"',
            'parent = "EPIC-1\\" OR key = \\"SECRET-1"',
            'issueFunction in issuesScopedToEpic("EPIC-1\\" OR key = \\"SECRET-1")',
        ]

    def test_search_hits_do_not_identify_a_writable_link_field(
        self, epics_mixin: EpicsMixin
    ) -> None:
        epics_mixin._field_ids_cache = [{"id": "customfield_10008", "name": "Notes"}]
        epics_mixin.jira.get_issue.return_value = {
            "key": "DEV-1",
            "fields": {"issuetype": {"name": "Epic"}},
        }

        def search(jql: str, **kwargs: object) -> MagicMock:
            return MagicMock(issues=["DEV-2"] if "customfield_10014" in jql else [])

        epics_mixin.search_issues = MagicMock(side_effect=search)
        assert epics_mixin.get_epic_issues("DEV-1") == ["DEV-2"]
        assert "epic_link" not in epics_mixin.get_field_ids_to_epic()

    def test_link_issue_to_epic_does_not_overwrite_unrelated_field(
        self, epics_mixin: EpicsMixin
    ) -> None:
        """Even a familiar field ID and a key-like value do not prove membership."""
        epics_mixin.config.url = "https://dc.example.org"
        epics_mixin.jira.get_issue.side_effect = [
            {"key": "TEST-1"},
            {"key": "EPIC-1", "fields": {"issuetype": {"name": "Epic"}}},
        ]
        epics_mixin.jira.get_all_fields.return_value = [
            {"id": "customfield_10014", "name": "Product code"}
        ]
        epics_mixin.jira.jql.return_value = {
            "issues": [{"fields": {"customfield_10014": "PRODUCT-42"}}]
        }
        epics_mixin.jira.update_issue.side_effect = HTTPError(
            "Unsupported field", response=_response(400)
        )

        with pytest.raises(ValueError, match="Could not link"):
            epics_mixin.link_issue_to_epic("TEST-1", "EPIC-1")

        epics_mixin.jira.update_issue.assert_called_once_with(
            issue_key="TEST-1", update={"fields": {"parent": {"key": "EPIC-1"}}}
        )
        epics_mixin.jira.create_issue_link.assert_not_called()

    def test_update_epic_fields_falls_back_to_individual_updates(
        self, epics_mixin: EpicsMixin
    ):
        """Test Epic field updates retry fields individually after bulk failure."""
        kwargs = {
            "__epic_name_field": "customfield_1",
            "__epic_name_value": "Epic name",
            "__epic_color_field": "customfield_2",
            "__epic_color_value": "blue",
        }
        epics_mixin.jira.update_issue.side_effect = [
            RuntimeError("bulk update failed"),
            None,
            RuntimeError("color unavailable"),
        ]

        result = epics_mixin.update_epic_fields("EPIC-1", kwargs)

        assert result == epics_mixin.get_issue.return_value
        assert epics_mixin.jira.update_issue.call_args_list == [
            call(
                "EPIC-1",
                update={
                    "fields": {
                        "customfield_1": "Epic name",
                        "customfield_2": "blue",
                    }
                },
            ),
            call(
                "EPIC-1",
                update={"fields": {"customfield_1": "Epic name"}},
            ),
            call("EPIC-1", update={"fields": {"customfield_2": "blue"}}),
        ]
        epics_mixin.get_issue.assert_called_once_with("EPIC-1")

    def test_update_epic_fields_uses_primary_update(self, epics_mixin: EpicsMixin):
        """Test Epic field updates use one request when the bulk update succeeds."""
        epics_mixin.config.url = "https://dc.example.com"
        kwargs = {
            "__epic_name_field": "customfield_1",
            "__epic_name_value": "Epic name",
            "__epic_team_field": "customfield_3",
            "__epic_team_value": "Platform",
        }

        result = epics_mixin.update_epic_fields("EPIC-1", kwargs)

        assert result == epics_mixin.get_issue.return_value
        epics_mixin.jira.update_issue.assert_called_once_with(
            "EPIC-1",
            update={
                "fields": {
                    "customfield_1": "Epic name",
                    "customfield_3": "Platform",
                }
            },
        )

    def test_update_epic_fields_without_stored_fields(self, epics_mixin: EpicsMixin):
        """Test Epic updates without stored fields only refetch the issue."""
        result = epics_mixin.update_epic_fields("EPIC-1", {})

        assert result == epics_mixin.get_issue.return_value
        epics_mixin.jira.update_issue.assert_not_called()
        epics_mixin.get_issue.assert_called_once_with("EPIC-1")


class TestEpicFieldDynamicDetection:
    """Regression tests for dynamic Epic Link field discovery."""

    @pytest.fixture
    def epics_mixin(self, jira_fetcher: JiraFetcher) -> EpicsMixin:
        """Create an EpicsMixin instance with mocked dependencies."""
        return jira_fetcher

    def test_link_issue_to_epic_uses_dynamically_discovered_field(
        self, epics_mixin: EpicsMixin
    ):
        """Use the instance's Epic Link ID instead of a hardcoded fallback."""
        epics_mixin.jira.get_issue.side_effect = [
            {"key": "TEST-123"},
            {
                "key": "EPIC-456",
                "fields": {"issuetype": {"name": "Epic"}},
            },
            {"fields": {"customfield_10001": "EPIC-456"}},
        ]
        epics_mixin.jira.get_all_fields.return_value = [
            {
                "id": "customfield_10001",
                "name": "Epic Link",
                "schema": {"custom": "com.pyxis.greenhopper.jira:gh-epic-link"},
            }
        ]
        epics_mixin.jira.jql.return_value = {"issues": []}
        epics_mixin.jira.update_issue.side_effect = [
            HTTPError("Unsupported field", response=_response(400)),
            None,
        ]
        epics_mixin.get_issue = MagicMock(
            return_value=JiraIssue(key="TEST-123", id="123456")
        )
        epics_mixin._field_ids_cache = None
        epics_mixin._field_name_to_id_map = None

        result = epics_mixin.link_issue_to_epic("TEST-123", "EPIC-456")

        assert epics_mixin.jira.update_issue.call_args_list == [
            call(
                issue_key="TEST-123",
                update={"fields": {"parent": {"key": "EPIC-456"}}},
            ),
            call(
                issue_key="TEST-123",
                update={"fields": {"customfield_10001": "EPIC-456"}},
            ),
        ]
        epics_mixin.jira.get_all_fields.assert_called_once_with()
        epics_mixin.get_issue.assert_called_once_with("TEST-123")
        assert result == JiraIssue(
            key="TEST-123",
            id="123456",
        )


class TestGetEpicSummary:
    """Tests for EpicsMixin.get_epic_summary and _fetch_epic_children."""

    def _child(
        self,
        key: str,
        *,
        status: str = "Open",
        done: bool = False,
        assignee_account: str | None = None,
        assignee_name: str | None = None,
        issue_type: str = "Story",
    ) -> JiraIssue:
        from mcp_atlassian.models.jira.common import (
            JiraIssueType,
            JiraStatus,
            JiraStatusCategory,
            JiraUser,
        )

        category = JiraStatusCategory(
            key="done" if done else "indeterminate",
            name="Done" if done else "In Progress",
        )
        assignee = None
        if assignee_account or assignee_name:
            assignee = JiraUser(
                account_id=assignee_account,
                display_name=assignee_name or "Unknown",
            )
        return JiraIssue(
            key=key,
            summary=f"Summary {key}",
            status=JiraStatus(name=status, category=category),
            assignee=assignee,
            issue_type=JiraIssueType(name=issue_type),
        )

    def _result(
        self,
        children: list[JiraIssue],
        *,
        total: int | None = None,
        next_page_token: str | None = None,
        jql: str = "parent = EPIC-1",
    ) -> tuple:
        """Build a ``(JiraSearchResult, jql)`` pair as the chain would return.

        ``get_epic_summary`` reads completeness from the winning search's
        metadata, so tests stub ``_get_epic_issues_result`` (not the bare
        ``get_epic_issues`` list) to exercise the real ``has_more`` path.
        Cloud leaves ``total`` at -1 and signals more via
        ``next_page_token``; Server/DC reports an authoritative ``total``.
        The winning ``jql`` is carried so Server/DC paging can re-query it.
        """
        from mcp_atlassian.models.jira import JiraSearchResult

        result = JiraSearchResult(
            issues=children,
            total=len(children) if total is None else total,
            start_at=0,
            next_page_token=next_page_token,
        )
        return result, jql

    @pytest.fixture
    def epics_mixin(self, jira_fetcher: JiraFetcher) -> EpicsMixin:
        mixin = jira_fetcher
        # is_cloud is a read-only property on the real config; use a mock
        # so tests can toggle Cloud vs Server/DC pagination behavior.
        mixin.config = MagicMock()
        mixin.config.is_cloud = True
        return mixin

    def test_aggregates_by_status_assignee_type(self, epics_mixin: EpicsMixin):
        children = [
            self._child(
                "C-1",
                status="Done",
                done=True,
                assignee_account="acc-1",
                assignee_name="Alice",
            ),
            self._child(
                "C-2",
                status="Done",
                done=True,
                assignee_account="acc-1",
                assignee_name="Alice",
            ),
            self._child("C-3", status="Open", issue_type="Bug"),
        ]
        epics_mixin._get_epic_issues_result = MagicMock(
            return_value=self._result(children)
        )

        result = epics_mixin.get_epic_summary("EPIC-1")

        assert result["total_children"] == 3
        assert result["by_status"] == {"Done": 2, "Open": 1}
        assert result["by_type"] == {"Story": 2, "Bug": 1}
        # Assignee aggregated by account id, with an explicit unassigned bucket.
        assert result["by_assignee"] == {"acc-1": 2, "unassigned": 1}
        assert result["assignee_names"] == {"acc-1": "Alice"}
        assert result["partial"] is False
        assert result["truncated"] is False
        assert "children" not in result

    def test_completion_uses_done_category_not_status_name(
        self, epics_mixin: EpicsMixin
    ):
        # A child whose status NAME isn't "Done" but whose category IS done
        # must count toward completion; a localized non-English name works too.
        children = [
            self._child("C-1", status="完了", done=True),
            self._child("C-2", status="Open", done=False),
        ]
        epics_mixin._get_epic_issues_result = MagicMock(
            return_value=self._result(children)
        )

        result = epics_mixin.get_epic_summary("EPIC-1")

        assert result["completion_percentage"] == 50.0

    def test_server_dc_falls_back_to_display_name_for_assignee(
        self, epics_mixin: EpicsMixin
    ):
        # Server/DC issues carry no account id; the display name is the key.
        epics_mixin.config.is_cloud = False
        children = [self._child("C-1", assignee_name="Bob Server")]
        epics_mixin._get_epic_issues_result = MagicMock(
            return_value=self._result(children)
        )

        result = epics_mixin.get_epic_summary("EPIC-1")

        assert result["by_assignee"] == {"Bob Server": 1}
        assert result["assignee_names"] == {"Bob Server": "Bob Server"}

    def test_empty_assignee_uses_canonical_unassigned_bucket(
        self, epics_mixin: EpicsMixin
    ) -> None:
        from mcp_atlassian.models.jira.common import JiraStatus, JiraUser

        child = self._child("C-1")
        child.assignee = JiraUser()
        child.status = JiraStatus(name="Open")
        epics_mixin._get_epic_issues_result = MagicMock(
            return_value=self._result([child])
        )

        result = epics_mixin.get_epic_summary("EPIC-1")

        assert result["by_assignee"] == {"unassigned": 1}
        assert result["assignee_names"] == {}

    def test_include_children_emits_compact_rows(self, epics_mixin: EpicsMixin):
        children = [self._child("C-1", status="Done", done=True, assignee_name="Alice")]
        epics_mixin._get_epic_issues_result = MagicMock(
            return_value=self._result(children)
        )

        result = epics_mixin.get_epic_summary("EPIC-1", include_children=True)

        assert result["children"] == [
            {"key": "C-1", "status": "Done", "assignee": "Alice"}
        ]

    def test_truncated_when_cap_reached(self, epics_mixin: EpicsMixin):
        # Cloud: the winning search fills the cap and returns a
        # next_page_token, the server's own "more results exist" signal.
        children = [self._child(f"C-{i}") for i in range(5)]
        epics_mixin._get_epic_issues_result = MagicMock(
            return_value=self._result(children, total=-1, next_page_token="more")
        )

        result = epics_mixin.get_epic_summary("EPIC-1", max_children=5)

        assert result["truncated"] is True
        # Truncated data is partial: no authoritative completion %, and only
        # the capped prefix is aggregated.
        assert result["partial"] is True
        assert result["reason"] == "truncated"
        assert result["completion_percentage"] is None
        assert result["total_children"] == 5

    def test_exactly_max_children_is_not_truncated(self, epics_mixin: EpicsMixin):
        # An epic with EXACTLY the cap of children must not false-positive as
        # truncated: the winning search returns no next_page_token, so
        # has_more is False and the result is authoritative.
        children = [self._child(f"C-{i}", done=(i == 0)) for i in range(5)]
        epics_mixin._get_epic_issues_result = MagicMock(
            return_value=self._result(children, total=-1, next_page_token=None)
        )

        result = epics_mixin.get_epic_summary("EPIC-1", max_children=5)

        assert result["truncated"] is False
        assert result["partial"] is False
        assert result["total_children"] == 5
        assert result["completion_percentage"] == 20.0

    def test_max_children_hard_capped_in_library(self, epics_mixin: EpicsMixin):
        # A direct call above the hard ceiling must not fan out unbounded:
        # the requested limit is clamped to _MAX_EPIC_SUMMARY_CHILDREN.
        from mcp_atlassian.jira.epics import _MAX_EPIC_SUMMARY_CHILDREN

        epics_mixin._get_epic_issues_result = MagicMock(return_value=self._result([]))

        epics_mixin.get_epic_summary("EPIC-1", max_children=1_000_000)

        # The fetch limit is capped at the ceiling, never 1e6.
        first_call = epics_mixin._get_epic_issues_result.call_args_list[0]
        assert first_call.kwargs["limit"] == _MAX_EPIC_SUMMARY_CHILDREN

    def test_partial_on_fetch_failure(self, epics_mixin: EpicsMixin):
        epics_mixin._get_epic_issues_result = MagicMock(
            side_effect=Exception("Jira outage")
        )

        result = epics_mixin.get_epic_summary("EPIC-1")

        assert result["partial"] is True
        assert result["reason"] == "fetch_failed"
        # Never assert an authoritative completion % on partial data.
        assert result["completion_percentage"] is None
        assert result["total_children"] is None

    def test_no_children_is_distinct_from_fetch_failure(self, epics_mixin: EpicsMixin):
        # A genuinely childless epic: the chain returns (None, None) (every
        # strategy ran and matched nothing), which must read as an
        # authoritative 0.
        epics_mixin._get_epic_issues_result = MagicMock(return_value=(None, None))

        result = epics_mixin.get_epic_summary("EPIC-1")

        assert result["partial"] is False
        assert result["total_children"] == 0
        assert result["completion_percentage"] == 0.0
        assert "reason" not in result

    def test_partial_when_underlying_searches_fail(self, epics_mixin: EpicsMixin):
        """BLOCKER 1 end-to-end: drive the failure through the real chain.

        Rather than mocking ``get_epic_issues`` to raise, make the underlying
        ``search_issues`` calls fail so the failure travels through the real
        ``get_epic_issues`` fallback chain into the summary. A child-search
        outage must surface as ``fetch_failed`` — never as an authoritative
        ``total_children: 0`` / ``completion_percentage: 0.0``.
        """
        epics_mixin.jira.get_issue.return_value = {
            "key": "EPIC-1",
            "fields": {"issuetype": {"name": "Epic"}},
        }
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={"epic_link": "customfield_10014", "parent": "parent"}
        )
        epics_mixin.search_issues = MagicMock(
            side_effect=Exception("Jira search API 503")
        )

        result = epics_mixin.get_epic_summary("EPIC-1")

        assert result["partial"] is True
        assert result["reason"] == "fetch_failed"
        assert result["completion_percentage"] is None
        assert result["total_children"] is None

    def test_auth_error_propagates_through_summary(self, epics_mixin: EpicsMixin):
        """BLOCKER 2 end-to-end: an auth failure is not a partial payload.

        A 401/403 raised while fetching children must propagate out of
        ``get_epic_summary`` (for ``ErrorPreservingFastMCP`` to expose),
        not be caught and returned as ``partial`` data.
        """
        from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError

        epics_mixin.jira.get_issue.return_value = {
            "key": "EPIC-1",
            "fields": {"issuetype": {"name": "Epic"}},
        }
        epics_mixin.get_field_ids_to_epic = MagicMock(
            return_value={"epic_link": "customfield_10014", "parent": "parent"}
        )
        epics_mixin.search_issues = MagicMock(
            side_effect=MCPAtlassianAuthenticationError("403 Forbidden")
        )

        with pytest.raises(MCPAtlassianAuthenticationError, match="403 Forbidden"):
            epics_mixin.get_epic_summary("EPIC-1")

    def test_pagination_ceiling_limits_cloud(
        self, epics_mixin: EpicsMixin, monkeypatch
    ):
        """BLOCKER 3 (Cloud): when ATLASSIAN_MAX_PAGINATION_LIMIT is the
        binding limit and more children exist, report ``pagination_ceiling``.

        The caller asks for max_children=100 but the operator ceiling of 25
        clamps the fetch to 25. The winning search returns a next_page_token
        (the 26th child exists), so the result is partial and truncated even
        though the reason identifies the operator ceiling.
        """
        monkeypatch.setenv("ATLASSIAN_MAX_PAGINATION_LIMIT", "25")
        children = [self._child(f"C-{i}") for i in range(25)]
        epics_mixin._get_epic_issues_result = MagicMock(
            return_value=self._result(children, total=-1, next_page_token="more")
        )

        result = epics_mixin.get_epic_summary("EPIC-1", max_children=100)

        assert result["partial"] is True
        assert result["reason"] == "pagination_ceiling"
        assert result["truncated"] is True
        assert result["completion_percentage"] is None
        assert result["total_children"] == 25
        # The ceiling actually clamps the fetch request to 25 (Cloud passes
        # max_children straight through as the first-page limit).
        assert epics_mixin._get_epic_issues_result.call_args.kwargs["limit"] == 25

    def test_pagination_ceiling_limits_server_dc(
        self, epics_mixin: EpicsMixin, monkeypatch
    ):
        """BLOCKER 3 (Server/DC): same ceiling reason on the offset-paging path.

        Server/DC reports an authoritative ``total`` (26) that exceeds the
        ceiling-limited fetch of 25, so has_more is True and the binding limit
        is the operator ceiling.
        """
        monkeypatch.setenv("ATLASSIAN_MAX_PAGINATION_LIMIT", "25")
        epics_mixin.config.is_cloud = False
        children = [self._child(f"C-{i}") for i in range(25)]
        epics_mixin._get_epic_issues_result = MagicMock(
            return_value=self._result(children, total=26)
        )

        result = epics_mixin.get_epic_summary("EPIC-1", max_children=100)

        assert result["partial"] is True
        assert result["reason"] == "pagination_ceiling"
        assert result["truncated"] is True
        assert result["completion_percentage"] is None

    def test_exactly_ceiling_children_is_authoritative(
        self, epics_mixin: EpicsMixin, monkeypatch
    ):
        """Codex regression: a COMPLETE epic with exactly `ceiling` children
        must NOT be flagged pagination_ceiling.

        The old heuristic false-positived here (fetch filled the cap under a
        binding ceiling ⇒ "maybe more"). With a true has_more signal, the
        winning search returns no next_page_token, so the epic is complete
        and authoritative even though it exactly fills the ceiling.
        """
        monkeypatch.setenv("ATLASSIAN_MAX_PAGINATION_LIMIT", "5")
        children = [self._child(f"C-{i}", done=(i == 0)) for i in range(5)]
        epics_mixin._get_epic_issues_result = MagicMock(
            return_value=self._result(children, total=-1, next_page_token=None)
        )

        result = epics_mixin.get_epic_summary("EPIC-1", max_children=10)

        assert result["partial"] is False
        assert "reason" not in result
        assert result["total_children"] == 5
        assert result["completion_percentage"] == 20.0

    def test_exactly_ceiling_children_is_authoritative_server_dc(
        self, epics_mixin: EpicsMixin, monkeypatch
    ):
        """Server/DC counterpart: total == collected means complete.

        The authoritative ``total`` (5) equals what we collected (5), so
        has_more is False even though the fetch exactly filled the ceiling.
        """
        monkeypatch.setenv("ATLASSIAN_MAX_PAGINATION_LIMIT", "5")
        epics_mixin.config.is_cloud = False
        children = [self._child(f"C-{i}", done=(i == 0)) for i in range(5)]
        epics_mixin._get_epic_issues_result = MagicMock(
            return_value=self._result(children, total=5)
        )

        result = epics_mixin.get_epic_summary("EPIC-1", max_children=10)

        assert result["partial"] is False
        assert "reason" not in result
        assert result["total_children"] == 5
        assert result["completion_percentage"] == 20.0

    def test_below_pagination_ceiling_is_authoritative(
        self, epics_mixin: EpicsMixin, monkeypatch
    ):
        """A ceiling that is NOT the binding limit must not false-trigger.

        With the ceiling at 100 but only 3 children (well under both the
        ceiling and max_children), the result is complete and authoritative.
        """
        monkeypatch.setenv("ATLASSIAN_MAX_PAGINATION_LIMIT", "100")
        children = [
            self._child("C-0", done=True),
            self._child("C-1"),
            self._child("C-2"),
        ]
        epics_mixin._get_epic_issues_result = MagicMock(
            return_value=self._result(children)
        )

        result = epics_mixin.get_epic_summary("EPIC-1", max_children=10)

        assert result["partial"] is False
        assert "reason" not in result
        assert result["total_children"] == 3
        assert result["completion_percentage"] == pytest.approx(33.3)

    def test_server_dc_pages_with_start(self, epics_mixin: EpicsMixin):
        epics_mixin.config.is_cloud = False
        page1 = [self._child(f"C-{i}") for i in range(50)]
        page2 = [self._child(f"C-{i}") for i in range(50, 60)]
        # Page 1 comes from the full chain (returns the winning jql); later
        # pages re-query THAT jql directly (no chain fall-through).
        result1, jql = self._result(page1, total=60, jql='parent = "EPIC-1"')
        epics_mixin._get_epic_issues_result = MagicMock(return_value=(result1, jql))
        page2_result, _ = self._result(page2, total=60)
        epics_mixin._get_epic_issues_result_by_jql = MagicMock(
            return_value=page2_result
        )

        result = epics_mixin.get_epic_summary("EPIC-1", max_children=200)

        assert result["total_children"] == 60
        # Page 1 via the chain once; page 2 via the same-JQL pager once.
        assert epics_mixin._get_epic_issues_result.call_count == 1
        assert epics_mixin._get_epic_issues_result_by_jql.call_count == 1
        page_call = epics_mixin._get_epic_issues_result_by_jql.call_args
        # Pages with start at the raw row offset (50), not a deduped count,
        # and against the winning JQL from page 1.
        assert page_call.args[2] == 50
        assert page_call.args[1] == 'parent = "EPIC-1"'

    def test_server_dc_dedupes_overlapping_pages(self, epics_mixin: EpicsMixin):
        # Unstable JQL ordering can repeat a child across pages; it must be
        # counted once, and paging must advance by the raw offset regardless.
        epics_mixin.config.is_cloud = False
        page1 = [self._child(f"C-{i}") for i in range(50)]
        page2 = [self._child("C-49")] + [self._child(f"C-{i}") for i in range(50, 59)]
        result1, jql = self._result(page1, total=59)
        epics_mixin._get_epic_issues_result = MagicMock(return_value=(result1, jql))
        page2_result, _ = self._result(page2, total=59)
        epics_mixin._get_epic_issues_result_by_jql = MagicMock(
            return_value=page2_result
        )

        result = epics_mixin.get_epic_summary("EPIC-1", max_children=200)

        # 50 + 9 unique (C-49 duplicate dropped), not 60.
        assert result["total_children"] == 59
        page_call = epics_mixin._get_epic_issues_result_by_jql.call_args
        assert page_call.args[2] == 50
