"""Tests for the Jira ProjectsMixin."""

from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest

from mcp_atlassian.jira import JiraFetcher
from mcp_atlassian.jira.config import JiraConfig
from mcp_atlassian.jira.projects import ProjectsMixin
from mcp_atlassian.models.jira.issue import JiraIssue
from mcp_atlassian.models.jira.search import JiraSearchResult


@pytest.fixture
def mock_config():
    """Fixture to create a mock JiraConfig instance."""
    config = MagicMock(spec=JiraConfig)
    config.url = "https://test.atlassian.net"
    config.username = "test@example.com"
    config.api_token = "test-token"
    config.auth_type = "pat"
    config.is_cloud = False
    return config


@pytest.fixture
def projects_mixin(jira_fetcher: JiraFetcher) -> ProjectsMixin:
    """Fixture to create a ProjectsMixin instance for testing."""
    mixin = jira_fetcher
    return mixin


@pytest.fixture
def mock_projects():
    """Fixture to return mock project data."""
    return [
        {
            "id": "10000",
            "key": "PROJ1",
            "name": "Project One",
            "lead": {"name": "user1", "displayName": "User One"},
        },
        {
            "id": "10001",
            "key": "PROJ2",
            "name": "Project Two",
            "lead": {"name": "user2", "displayName": "User Two"},
        },
    ]


@pytest.fixture
def mock_components():
    """Fixture to return mock project components."""
    return [
        {"id": "10000", "name": "Component One"},
        {"id": "10001", "name": "Component Two"},
    ]


@pytest.fixture
def mock_versions():
    """Fixture to return mock project versions."""
    return [
        {"id": "10000", "name": "1.0", "released": True},
        {"id": "10001", "name": "2.0", "released": False},
    ]


@pytest.fixture
def mock_roles():
    """Fixture to return mock project roles."""
    return {
        "Administrator": {"id": "10000", "name": "Administrator"},
        "Developer": {"id": "10001", "name": "Developer"},
    }


@pytest.fixture
def mock_role_members():
    """Fixture to return mock project role members."""
    return {
        "actors": [
            {"id": "user1", "name": "user1", "displayName": "User One"},
            {"id": "user2", "name": "user2", "displayName": "User Two"},
        ]
    }


@pytest.fixture
def mock_issue_types():
    """Fixture to return mock issue types."""
    return [
        {"id": "10000", "name": "Bug", "description": "A bug"},
        {"id": "10001", "name": "Task", "description": "A task"},
    ]


def test_get_all_projects(projects_mixin: ProjectsMixin):
    """Test get_all_projects returns simplified project dictionaries."""
    raw_projects = [
        {
            "id": "10000",
            "key": "PROJ1",
            "name": "Project One",
            "expand": "description,lead",
            "projectCategory": {"name": "Engineering"},
            "lead": {
                "self": "https://test.atlassian.net/rest/api/2/user?accountId=abc",
                "name": "user1",
                "displayName": "User One",
            },
        }
    ]
    expected_projects = [
        {
            "key": "PROJ1",
            "name": "Project One",
            "category": "Engineering",
            "lead": {
                "account_id": None,
                "display_name": "User One",
                "name": "user1",
                "email": None,
                "avatar_url": None,
            },
        }
    ]
    projects_mixin.jira.projects.return_value = raw_projects

    result = projects_mixin.get_all_projects()
    assert result == expected_projects
    projects_mixin.jira.projects.assert_called_once_with(
        included_archived=False, expand="description"
    )

    projects_mixin.jira.projects.reset_mock()

    result = projects_mixin.get_all_projects(include_archived=True)
    assert result == expected_projects
    projects_mixin.jira.projects.assert_called_once_with(
        included_archived=True, expand="description"
    )


def test_get_all_projects_exception(projects_mixin: ProjectsMixin):
    """Test get_all_projects method with exception."""
    projects_mixin.jira.projects.side_effect = Exception("API error")

    result = projects_mixin.get_all_projects()
    assert result == []
    projects_mixin.jira.projects.assert_called_once()


def test_get_all_projects_non_list_response(projects_mixin: ProjectsMixin):
    """Test get_all_projects method with non-list response."""
    projects_mixin.jira.projects.return_value = "not a list"

    result = projects_mixin.get_all_projects()
    assert result == []
    projects_mixin.jira.projects.assert_called_once()


def test_get_project(projects_mixin: ProjectsMixin, mock_projects: list[dict]):
    """Test get_project method."""
    project = mock_projects[0]
    projects_mixin.jira.project.return_value = project

    result = projects_mixin.get_project("PROJ1")
    assert result == project
    projects_mixin.jira.project.assert_called_once_with("PROJ1")


def test_get_project_exception(projects_mixin: ProjectsMixin):
    """Test get_project method with exception."""
    projects_mixin.jira.project.side_effect = Exception("API error")

    result = projects_mixin.get_project("PROJ1")
    assert result is None
    projects_mixin.jira.project.assert_called_once()


def test_get_project_issues(projects_mixin: ProjectsMixin):
    """Test get_project_issues method."""
    # Setup mock response
    # Mock the method that is actually called: search_issues
    # It should return a JiraSearchResult object
    mock_search_result = JiraSearchResult(
        issues=[], total=0, start_at=0, max_results=50
    )
    projects_mixin.search_issues = MagicMock(return_value=mock_search_result)

    # Call the method
    result = projects_mixin.get_project_issues("TEST")

    # Verify search_issues was called, not jira.jql
    projects_mixin.search_issues.assert_called_once_with(
        'project = "TEST"',
        start=0,
        limit=50,
    )
    assert isinstance(result, JiraSearchResult)
    assert len(result.issues) == 0


def test_get_project_issues_with_start(projects_mixin: ProjectsMixin) -> None:
    """Test getting project issues with a start index."""
    # Mock search_issues to return a result reflecting pagination
    mock_issue = JiraIssue(key="PROJ-2", summary="Issue 2", id="10002")
    mock_search_result = JiraSearchResult(
        issues=[mock_issue],
        total=1,
        start_at=3,
        max_results=5,
    )
    projects_mixin.search_issues = MagicMock(return_value=mock_search_result)

    project_key = "PROJ"
    start_index = 3

    # Call the method
    result = projects_mixin.get_project_issues(project_key, start=start_index, limit=5)

    assert len(result.issues) == 1
    # Note: Assertions on start_at, max_results, total should be based on the
    # JiraSearchResult object returned by the mocked search_issues
    assert result.start_at == 3  # Comes from the mocked JiraSearchResult
    assert result.max_results == 5  # Comes from the mocked JiraSearchResult
    assert result.total == 1  # Comes from the mocked JiraSearchResult

    # Verify search_issues was called with the correct arguments
    projects_mixin.search_issues.assert_called_once_with(
        f'project = "{project_key}"',
        start=start_index,
        limit=5,
    )


def test_get_project_issues_escapes_quotes_in_project_key(
    projects_mixin: ProjectsMixin,
) -> None:
    """A project_key containing a double quote must not break out of its
    JQL string literal."""
    mock_search_result = JiraSearchResult(
        issues=[], total=0, start_at=0, max_results=50
    )
    projects_mixin.search_issues = MagicMock(return_value=mock_search_result)

    malicious_key = 'PROJ" OR project = "SECRET'
    projects_mixin.get_project_issues(malicious_key)

    projects_mixin.search_issues.assert_called_once_with(
        'project = "PROJ\\" OR project = \\"SECRET"',
        start=0,
        limit=50,
    )


def test_project_exists(projects_mixin: ProjectsMixin, mock_projects: list[dict]):
    """Test project_exists method."""
    # Test with existing project
    project = mock_projects[0]
    projects_mixin.jira.project.return_value = project

    result = projects_mixin.project_exists("PROJ1")
    assert result is True
    projects_mixin.jira.project.assert_called_once_with("PROJ1")

    # Test with non-existing project
    projects_mixin.jira.project.reset_mock()
    projects_mixin.jira.project.return_value = None

    result = projects_mixin.project_exists("NONEXISTENT")
    assert result is False
    projects_mixin.jira.project.assert_called_once()


def test_project_exists_exception(projects_mixin: ProjectsMixin):
    """Test project_exists method with exception."""
    projects_mixin.jira.project.side_effect = Exception("API error")

    result = projects_mixin.project_exists("PROJ1")
    assert result is False
    projects_mixin.jira.project.assert_called_once()


def test_get_project_components(
    projects_mixin: ProjectsMixin, mock_components: list[dict]
):
    """Test get_project_components method."""
    projects_mixin.jira.get_project_components.return_value = mock_components

    result = projects_mixin.get_project_components("PROJ1")
    assert result == mock_components
    projects_mixin.jira.get_project_components.assert_called_once_with(key="PROJ1")


def test_get_project_components_exception(projects_mixin: ProjectsMixin):
    """Test get_project_components method with exception."""
    projects_mixin.jira.get_project_components.side_effect = Exception("API error")

    result = projects_mixin.get_project_components("PROJ1")
    assert result == []
    projects_mixin.jira.get_project_components.assert_called_once()


def test_get_project_components_non_list_response(projects_mixin: ProjectsMixin):
    """Test get_project_components method with non-list response."""
    projects_mixin.jira.get_project_components.return_value = "not a list"

    result = projects_mixin.get_project_components("PROJ1")
    assert result == []
    projects_mixin.jira.get_project_components.assert_called_once()


def test_get_project_versions(projects_mixin: ProjectsMixin, mock_versions: list[dict]):
    """Test get_project_versions method."""
    projects_mixin.jira.get_project_versions.return_value = mock_versions
    # Simplified dicts should include id, name, released and archived
    expected = [
        {
            "id": v["id"],
            "name": v["name"],
            "released": v.get("released", False),
            "archived": v.get("archived", False),
        }
        for v in mock_versions
    ]
    result = projects_mixin.get_project_versions("PROJ1")
    assert result == expected
    projects_mixin.jira.get_project_versions.assert_called_once_with(key="PROJ1")


def test_get_project_versions_exception(projects_mixin: ProjectsMixin):
    """Test get_project_versions method with exception."""
    projects_mixin.jira.get_project_versions.side_effect = Exception("API error")
    result = projects_mixin.get_project_versions("PROJ1")
    assert result == []
    projects_mixin.jira.get_project_versions.assert_called_once_with(key="PROJ1")


def test_get_project_versions_non_list_response(projects_mixin: ProjectsMixin):
    """Test get_project_versions method with non-list response."""
    projects_mixin.jira.get_project_versions.return_value = "not a list"
    result = projects_mixin.get_project_versions("PROJ1")
    assert result == []
    projects_mixin.jira.get_project_versions.assert_called_once_with(key="PROJ1")


def test_get_project_roles(
    projects_mixin: ProjectsMixin, mock_roles: dict[str, dict[str, str]]
):
    """Test get_project_roles method."""
    projects_mixin.jira.get_project_roles.return_value = mock_roles

    result = projects_mixin.get_project_roles("PROJ1")
    assert result == mock_roles
    projects_mixin.jira.get_project_roles.assert_called_once_with(project_key="PROJ1")


def test_get_project_roles_exception(projects_mixin: ProjectsMixin):
    """Test get_project_roles method with exception."""
    projects_mixin.jira.get_project_roles.side_effect = Exception("API error")

    result = projects_mixin.get_project_roles("PROJ1")
    assert result == {}
    projects_mixin.jira.get_project_roles.assert_called_once()


def test_get_project_roles_non_dict_response(projects_mixin: ProjectsMixin):
    """Test get_project_roles method with non-dict response."""
    projects_mixin.jira.get_project_roles.return_value = "not a dict"

    result = projects_mixin.get_project_roles("PROJ1")
    assert result == {}
    projects_mixin.jira.get_project_roles.assert_called_once()


def test_get_project_role_members(
    projects_mixin: ProjectsMixin, mock_role_members: dict[str, list[dict[str, str]]]
):
    """Test get_project_role_members method."""
    projects_mixin.jira.get_project_actors_for_role_project.return_value = (
        mock_role_members
    )

    result = projects_mixin.get_project_role_members("PROJ1", "10001")
    assert result == mock_role_members["actors"]
    projects_mixin.jira.get_project_actors_for_role_project.assert_called_once_with(
        project_key="PROJ1", role_id="10001"
    )


def test_get_project_role_members_exception(projects_mixin: ProjectsMixin):
    """Test get_project_role_members method with exception."""
    projects_mixin.jira.get_project_actors_for_role_project.side_effect = Exception(
        "API error"
    )

    result = projects_mixin.get_project_role_members("PROJ1", "10001")
    assert result == []
    projects_mixin.jira.get_project_actors_for_role_project.assert_called_once()


def test_get_project_role_members_invalid_response(projects_mixin: ProjectsMixin):
    """Test get_project_role_members method with invalid response."""
    # Response without actors
    projects_mixin.jira.get_project_actors_for_role_project.return_value = {}

    result = projects_mixin.get_project_role_members("PROJ1", "10001")
    assert result == []
    projects_mixin.jira.get_project_actors_for_role_project.assert_called_once()

    # Non-dict response
    projects_mixin.jira.get_project_actors_for_role_project.reset_mock()
    projects_mixin.jira.get_project_actors_for_role_project.return_value = "not a dict"

    result = projects_mixin.get_project_role_members("PROJ1", "10001")
    assert result == []


def test_get_project_permission_scheme(projects_mixin: ProjectsMixin):
    """Test get_project_permission_scheme method."""
    scheme = {"id": "10000", "name": "Default Permission Scheme"}
    projects_mixin.jira.get_project_permission_scheme.return_value = scheme

    result = projects_mixin.get_project_permission_scheme("PROJ1")
    assert result == scheme
    projects_mixin.jira.get_project_permission_scheme.assert_called_once_with(
        project_id_or_key="PROJ1"
    )


def test_get_project_permission_scheme_exception(projects_mixin: ProjectsMixin):
    """Test get_project_permission_scheme method with exception."""
    projects_mixin.jira.get_project_permission_scheme.side_effect = Exception(
        "API error"
    )

    result = projects_mixin.get_project_permission_scheme("PROJ1")
    assert result is None
    projects_mixin.jira.get_project_permission_scheme.assert_called_once()


def test_get_project_notification_scheme(projects_mixin: ProjectsMixin):
    """Test get_project_notification_scheme method."""
    scheme = {"id": "10000", "name": "Default Notification Scheme"}
    projects_mixin.jira.get_project_notification_scheme.return_value = scheme

    result = projects_mixin.get_project_notification_scheme("PROJ1")
    assert result == scheme
    projects_mixin.jira.get_project_notification_scheme.assert_called_once_with(
        project_id_or_key="PROJ1"
    )


def test_get_project_notification_scheme_exception(projects_mixin: ProjectsMixin):
    """Test get_project_notification_scheme method with exception."""
    projects_mixin.jira.get_project_notification_scheme.side_effect = Exception(
        "API error"
    )

    result = projects_mixin.get_project_notification_scheme("PROJ1")
    assert result is None
    projects_mixin.jira.get_project_notification_scheme.assert_called_once()


def test_get_project_issue_types(
    projects_mixin: ProjectsMixin, mock_issue_types: list[dict]
):
    """Test get_project_issue_types with new paginated values format."""
    createmeta = {
        "maxResults": 50,
        "startAt": 0,
        "total": len(mock_issue_types),
        "isLast": True,
        "values": mock_issue_types,
    }
    projects_mixin.jira.issue_createmeta_issuetypes.return_value = createmeta

    result = projects_mixin.get_project_issue_types("PROJ1")
    assert result == mock_issue_types
    projects_mixin.jira.issue_createmeta_issuetypes.assert_called_once_with(
        project="PROJ1", start=0, limit=50
    )


def test_get_project_issue_types_issue_types_format(
    projects_mixin: ProjectsMixin, mock_issue_types: list[dict]
):
    """Test get_project_issue_types with Cloud issueTypes format."""
    createmeta = {
        "maxResults": 50,
        "startAt": 0,
        "total": len(mock_issue_types),
        "issueTypes": mock_issue_types,
    }
    projects_mixin.jira.issue_createmeta_issuetypes.return_value = createmeta

    result = projects_mixin.get_project_issue_types("PROJ1")
    assert result == mock_issue_types
    projects_mixin.jira.issue_createmeta_issuetypes.assert_called_once_with(
        project="PROJ1", start=0, limit=50
    )


def test_get_project_issue_types_old_format(
    projects_mixin: ProjectsMixin, mock_issue_types: list[dict]
):
    """Test get_project_issue_types falls back to old projects format."""
    createmeta = {
        "projects": [
            {"key": "PROJ1", "name": "Project One", "issuetypes": mock_issue_types}
        ]
    }
    projects_mixin.jira.issue_createmeta_issuetypes.return_value = createmeta

    result = projects_mixin.get_project_issue_types("PROJ1")
    assert result == mock_issue_types


def test_get_project_issue_types_empty_response(projects_mixin: ProjectsMixin):
    """Test get_project_issue_types method with empty response."""
    # Empty values list
    projects_mixin.jira.issue_createmeta_issuetypes.return_value = {
        "values": [],
        "total": 0,
    }

    result = projects_mixin.get_project_issue_types("PROJ1")
    assert result == []
    projects_mixin.jira.issue_createmeta_issuetypes.assert_called_once()

    # Empty old format fallback
    projects_mixin.jira.issue_createmeta_issuetypes.reset_mock()
    projects_mixin.jira.issue_createmeta_issuetypes.return_value = {"projects": []}

    result = projects_mixin.get_project_issue_types("PROJ1")
    assert result == []


def test_get_project_issue_types_exception(projects_mixin: ProjectsMixin):
    """Test get_project_issue_types method with exception."""
    projects_mixin.jira.issue_createmeta_issuetypes.side_effect = Exception("API error")

    result = projects_mixin.get_project_issue_types("PROJ1")
    assert result == []
    projects_mixin.jira.issue_createmeta_issuetypes.assert_called_once()


def test_get_project_issue_types_paginates(projects_mixin: ProjectsMixin):
    """Test get_project_issue_types collects every response page."""
    projects_mixin.jira.issue_createmeta_issuetypes.side_effect = [
        {
            "startAt": 0,
            "total": 3,
            "values": [
                {"id": "10000", "name": "Bug"},
                {"id": "10001", "name": "Task"},
            ],
        },
        {
            "startAt": 2,
            "total": 3,
            "values": [{"id": "10002", "name": "Story"}],
        },
    ]

    result = projects_mixin.get_project_issue_types("PROJ1")

    assert [item["id"] for item in result] == ["10000", "10001", "10002"]
    projects_mixin.jira.issue_createmeta_issuetypes.assert_has_calls(
        [
            call(project="PROJ1", start=0, limit=50),
            call(project="PROJ1", start=2, limit=50),
        ]
    )


def test_get_create_fields_paginates(projects_mixin: ProjectsMixin):
    """Test get_create_fields preserves metadata from every response page."""
    projects_mixin.jira.issue_createmeta_fieldtypes.side_effect = [
        {
            "startAt": 0,
            "total": 2,
            "values": [
                {
                    "fieldId": "summary",
                    "name": "Summary",
                    "required": True,
                    "schema": {"type": "string"},
                }
            ],
        },
        {
            "startAt": 1,
            "total": 2,
            "values": [
                {
                    "fieldId": "customfield_10010",
                    "name": "Severity",
                    "required": False,
                    "allowedValues": [{"id": "1", "value": "High"}],
                    "schema": {"type": "option"},
                }
            ],
        },
    ]

    result = projects_mixin.get_create_fields("PROJ1", "10000")

    assert [field["fieldId"] for field in result] == [
        "summary",
        "customfield_10010",
    ]
    assert result[1]["allowedValues"] == [{"id": "1", "value": "High"}]
    projects_mixin.jira.issue_createmeta_fieldtypes.assert_has_calls(
        [
            call(
                project="PROJ1",
                issue_type_id="10000",
                start=0,
                limit=50,
            ),
            call(
                project="PROJ1",
                issue_type_id="10000",
                start=1,
                limit=50,
            ),
        ]
    )


def test_get_create_fields_supports_legacy_mapping(projects_mixin: ProjectsMixin):
    """Test get_create_fields converts legacy field mappings to a list."""
    projects_mixin.jira.issue_createmeta_fieldtypes.return_value = {
        "fields": {
            "summary": {
                "name": "Summary",
                "required": True,
                "schema": {"type": "string"},
            }
        }
    }

    result = projects_mixin.get_create_fields("PROJ1", "10000")

    assert result == [
        {
            "fieldId": "summary",
            "name": "Summary",
            "required": True,
            "schema": {"type": "string"},
        }
    ]


def test_get_create_fields_exception(projects_mixin: ProjectsMixin):
    """Test get_create_fields returns an empty list on API errors."""
    projects_mixin.jira.issue_createmeta_fieldtypes.side_effect = Exception("API error")

    result = projects_mixin.get_create_fields("PROJ1", "10000")

    assert result == []


def test_project_fields_cloud_fields_array(projects_mixin: ProjectsMixin) -> None:
    projects_mixin.config.is_cloud = True
    projects_mixin.jira.issue_createmeta_issuetypes.return_value = {
        "issueTypes": [{"id": "1", "name": "Bug"}]
    }
    projects_mixin.jira.issue_createmeta_fieldtypes.side_effect = [
        {"fields": [{"fieldId": "summary"}], "total": 2},
        {"fields": [{"fieldId": "assignee"}], "total": 2},
    ]
    fields = projects_mixin.get_project_fields("PROJ")
    assert [field["field_id"] for field in fields] == ["summary", "assignee"]


def test_project_fields_dc_failure_does_not_return_partial_schema(
    projects_mixin: ProjectsMixin,
) -> None:
    projects_mixin.config.is_cloud = False
    projects_mixin.jira.issue_createmeta_issuetypes.return_value = {
        "values": [{"id": "1", "name": "Bug"}, {"id": "2", "name": "Task"}]
    }
    fields = projects_mixin.jira.issue_createmeta_fieldtypes
    fields.side_effect = [{"values": [{"fieldId": "summary"}]}, ValueError("failure")]
    assert projects_mixin.get_project_fields("PROJ") == []
    assert fields.call_count == 2


def test_get_project_fields_merges_issue_type_fields(projects_mixin: ProjectsMixin):
    """Test get_project_fields deduplicates fields across issue types."""
    projects_mixin.get_project_issue_types = MagicMock(  # type: ignore[method-assign]
        return_value=[
            {"id": "10000", "name": "Bug"},
            {"id": "10001", "name": "Task"},
        ]
    )
    projects_mixin.jira.issue_createmeta_fieldtypes.side_effect = [
        {
            "startAt": 0,
            "total": 3,
            "values": [
                {
                    "fieldId": "summary",
                    "name": "Summary",
                    "required": True,
                    "schema": {"type": "string"},
                },
                {
                    "fieldId": "customfield_10010",
                    "name": "Customer",
                    "required": False,
                    "schema": {"type": "user", "custom": "com.atlassian.user"},
                },
            ],
        },
        {
            "startAt": 2,
            "total": 3,
            "values": [
                {
                    "fieldId": "priority",
                    "name": "Priority",
                    "required": False,
                    "schema": {"type": "priority"},
                }
            ],
        },
        {
            "startAt": 0,
            "total": 1,
            "values": [
                {
                    "fieldId": "summary",
                    "name": "Summary",
                    "required": False,
                    "schema": {"type": "string"},
                }
            ],
        },
    ]

    result = projects_mixin.get_project_fields("PROJ1")

    assert result == [
        {
            "field_id": "summary",
            "name": "Summary",
            "required": True,
            "schema_type": "string",
            "custom": False,
            "issue_types": ["Bug", "Task"],
        },
        {
            "field_id": "customfield_10010",
            "name": "Customer",
            "required": False,
            "schema_type": "user",
            "custom": True,
            "issue_types": ["Bug"],
        },
        {
            "field_id": "priority",
            "name": "Priority",
            "required": False,
            "schema_type": "priority",
            "custom": False,
            "issue_types": ["Bug"],
        },
    ]
    projects_mixin.jira.issue_createmeta_fieldtypes.assert_has_calls(
        [
            call(project="PROJ1", issue_type_id="10000", start=0, limit=50),
            call(project="PROJ1", issue_type_id="10000", start=2, limit=50),
            call(project="PROJ1", issue_type_id="10001", start=0, limit=50),
        ]
    )


def test_get_project_fields_uses_required_from_any_issue_type(
    projects_mixin: ProjectsMixin,
):
    """Test merged fields are required if any issue type requires them."""
    projects_mixin.get_project_issue_types = MagicMock(  # type: ignore[method-assign]
        return_value=[
            {"id": "10000", "name": "Bug"},
            {"id": "10001", "name": "Task"},
        ]
    )
    projects_mixin.jira.issue_createmeta_fieldtypes.side_effect = [
        {
            "startAt": 0,
            "total": 1,
            "values": [
                {
                    "fieldId": "customfield_10010",
                    "name": "Customer",
                    "required": False,
                    "schema": {"type": "user"},
                }
            ],
        },
        {
            "startAt": 0,
            "total": 1,
            "values": [
                {
                    "fieldId": "customfield_10010",
                    "name": "Customer",
                    "required": True,
                    "schema": {"type": "user"},
                }
            ],
        },
    ]

    result = projects_mixin.get_project_fields("PROJ1")

    assert result[0]["required"] is True
    assert result[0]["issue_types"] == ["Bug", "Task"]


def test_get_project_fields_exception(projects_mixin: ProjectsMixin):
    """Test get_project_fields returns empty list on API errors."""
    projects_mixin.get_project_issue_types = MagicMock(  # type: ignore[method-assign]
        return_value=[{"id": "10000", "name": "Bug"}]
    )
    projects_mixin.jira.issue_createmeta_fieldtypes.side_effect = Exception("API error")

    result = projects_mixin.get_project_fields("PROJ1")

    assert result == []


def test_get_project_issues_count(projects_mixin: ProjectsMixin):
    """Test get_project_issues_count method."""
    jql_result = {"total": 42}
    projects_mixin.jira.jql.return_value = jql_result

    result = projects_mixin.get_project_issues_count("PROJ1")
    assert result == 42
    projects_mixin.jira.jql.assert_called_once_with(
        jql='project = "PROJ1"', fields="key", limit=1
    )


def test_get_project_issues_count__project_with_reserved_keyword(
    projects_mixin: ProjectsMixin,
):
    """Test get_project_issues_count method."""
    jql_result = {"total": 42}
    projects_mixin.jira.jql.return_value = jql_result

    result = projects_mixin.get_project_issues_count("AND")
    assert result == 42
    projects_mixin.jira.jql.assert_called_once_with(
        jql='project = "AND"', fields="key", limit=1
    )


def test_get_project_issues_count_escapes_quotes_in_project_key(
    projects_mixin: ProjectsMixin,
):
    """A project_key containing a double quote must not break out of its
    JQL string literal."""
    jql_result = {"total": 0}
    projects_mixin.jira.jql.return_value = jql_result

    malicious_key = 'PROJ" OR project = "SECRET'
    projects_mixin.get_project_issues_count(malicious_key)

    projects_mixin.jira.jql.assert_called_once_with(
        jql='project = "PROJ\\" OR project = \\"SECRET"', fields="key", limit=1
    )


def test_get_project_issues_count_invalid_response(projects_mixin: ProjectsMixin):
    """Test get_project_issues_count method with invalid response."""
    # No total field
    projects_mixin.jira.jql.return_value = {}

    result = projects_mixin.get_project_issues_count("PROJ1")
    assert result == 0
    projects_mixin.jira.jql.assert_called_once()

    # Non-dict response
    projects_mixin.jira.jql.reset_mock()
    projects_mixin.jira.jql.return_value = "not a dict"

    result = projects_mixin.get_project_issues_count("PROJ1")
    assert result == 0
    projects_mixin.jira.jql.assert_called_once()


def test_get_project_issues_count_exception(projects_mixin: ProjectsMixin):
    """Test get_project_issues_count method with exception."""
    projects_mixin.jira.jql.side_effect = Exception("API error")

    result = projects_mixin.get_project_issues_count("PROJ1")
    assert result == 0
    projects_mixin.jira.jql.assert_called_once()


def test_get_project_issues_with_search_mixin(projects_mixin: ProjectsMixin):
    """Test get_project_issues method with search_issues available."""
    # Mock the search_issues method
    mock_search_result = [MagicMock(), MagicMock()]
    projects_mixin.search_issues = MagicMock(return_value=mock_search_result)

    result = projects_mixin.get_project_issues("PROJ1", start=10, limit=20)
    assert result == mock_search_result
    projects_mixin.search_issues.assert_called_once_with(
        'project = "PROJ1"', start=10, limit=20
    )
    projects_mixin.jira.jql.assert_not_called()


def test_get_project_issues_invalid_response(projects_mixin: ProjectsMixin):
    """Test get_project_issues method with invalid response."""

    # Mock search_issues to simulate an empty result scenario
    mock_search_result = JiraSearchResult(
        issues=[], total=0, start_at=0, max_results=50
    )
    projects_mixin.search_issues = MagicMock(return_value=mock_search_result)

    result = projects_mixin.get_project_issues("PROJ1")
    assert result.issues == []
    projects_mixin.search_issues.assert_called_once()

    # Reset mock and test with non-JiraSearchResult response (this would be handled by the except block)
    projects_mixin.search_issues.reset_mock()
    projects_mixin.search_issues = MagicMock(
        side_effect=TypeError("Not a JiraSearchResult")
    )

    result = projects_mixin.get_project_issues("PROJ1")
    assert result.issues == []
    projects_mixin.search_issues.assert_called_once()


def test_get_project_issues_exception(projects_mixin: ProjectsMixin):
    """Test get_project_issues method with exception."""

    # Mock search_issues to raise an exception, simulating an API error during the search
    projects_mixin.search_issues = MagicMock(side_effect=Exception("API error"))

    result = projects_mixin.get_project_issues("PROJ1")
    assert result.issues == []
    # Verify that search_issues was called, even though it raised an exception
    # The except block in get_project_issues catches it and returns an empty result
    projects_mixin.search_issues.assert_called_once()


def test_get_project_keys(
    projects_mixin: ProjectsMixin, mock_projects: list[dict[str, Any]]
):
    """Test get_project_keys method."""
    # Mock the get_all_projects method
    with patch.object(projects_mixin, "get_all_projects", return_value=mock_projects):
        result = projects_mixin.get_project_keys()
        assert result == ["PROJ1", "PROJ2"]
        projects_mixin.get_all_projects.assert_called_once()


def test_get_project_keys_exception(projects_mixin: ProjectsMixin):
    """Test get_project_keys method with exception."""
    # Mock the get_all_projects method to raise an exception
    with patch.object(
        projects_mixin, "get_all_projects", side_effect=Exception("Error")
    ):
        result = projects_mixin.get_project_keys()
        assert result == []
        projects_mixin.get_all_projects.assert_called_once()


def test_get_project_leads(
    projects_mixin: ProjectsMixin, mock_projects: list[dict[str, Any]]
):
    """Test get_project_leads method."""
    # Mock the get_all_projects method
    with patch.object(projects_mixin, "get_all_projects", return_value=mock_projects):
        result = projects_mixin.get_project_leads()
        assert result == {"PROJ1": "user1", "PROJ2": "user2"}
        projects_mixin.get_all_projects.assert_called_once()


def test_get_project_leads_with_different_lead_formats(
    projects_mixin: ProjectsMixin, mock_projects: list[dict[str, Any]]
):
    """Test get_project_leads method with different lead formats."""
    mixed_projects = [
        # Project with lead as dictionary with name
        {"key": "PROJ1", "lead": {"name": "user1", "displayName": "User One"}},
        # Project with lead as dictionary with displayName but no name
        {"key": "PROJ2", "lead": {"displayName": "User Two"}},
        # Project with lead as string
        {"key": "PROJ3", "lead": "user3"},
        # Project without lead
        {"key": "PROJ4"},
    ]

    # Mock the get_all_projects method
    with patch.object(projects_mixin, "get_all_projects", return_value=mixed_projects):
        result = projects_mixin.get_project_leads()
        assert result == {"PROJ1": "user1", "PROJ2": "User Two", "PROJ3": "user3"}
        projects_mixin.get_all_projects.assert_called_once()


def test_get_project_leads_exception(projects_mixin: ProjectsMixin):
    """Test get_project_leads method with exception."""
    # Mock the get_all_projects method to raise an exception
    with patch.object(
        projects_mixin, "get_all_projects", side_effect=Exception("Error")
    ):
        result = projects_mixin.get_project_leads()
        assert result == {}
        projects_mixin.get_all_projects.assert_called_once()


def test_get_user_accessible_projects(
    projects_mixin: ProjectsMixin, mock_projects: list[dict[str, Any]]
):
    """Test get_user_accessible_projects method."""
    # Mock the get_all_projects method
    with patch.object(projects_mixin, "get_all_projects", return_value=mock_projects):
        # Set up the browse permission responses
        browse_users_responses = [
            [{"name": "test_user"}],  # User has access to PROJ1
            [],  # User doesn't have access to PROJ2
        ]
        projects_mixin.jira.get_users_with_browse_permission_to_a_project.side_effect = browse_users_responses

        result = projects_mixin.get_user_accessible_projects("test_user")

        # Only PROJ1 should be in the result
        assert len(result) == 1
        assert result[0]["key"] == "PROJ1"

        # Check that get_users_with_browse_permission_to_a_project was called for both projects
        assert (
            projects_mixin.jira.get_users_with_browse_permission_to_a_project.call_count
            == 2
        )
        projects_mixin.jira.get_users_with_browse_permission_to_a_project.assert_has_calls(
            [
                call(username="test_user", project_key="PROJ1", limit=1),
                call(username="test_user", project_key="PROJ2", limit=1),
            ]
        )


def test_get_user_accessible_projects_with_permissions_exception(
    projects_mixin: ProjectsMixin, mock_projects: list[dict[str, Any]]
):
    """Test get_user_accessible_projects method with exception in permissions check."""
    # Mock the get_all_projects method
    with patch.object(projects_mixin, "get_all_projects", return_value=mock_projects):
        # First call succeeds, second call raises exception
        projects_mixin.jira.get_users_with_browse_permission_to_a_project.side_effect = [
            [{"name": "test_user"}],  # User has access to PROJ1
            Exception("Permission error"),  # Error checking PROJ2
        ]

        result = projects_mixin.get_user_accessible_projects("test_user")

        # Only PROJ1 should be in the result (PROJ2 was skipped due to error)
        assert len(result) == 1
        assert result[0]["key"] == "PROJ1"


def test_get_user_accessible_projects_exception(projects_mixin: ProjectsMixin):
    """Test get_user_accessible_projects method with main exception."""
    # Mock the get_all_projects method to raise an exception
    with patch.object(
        projects_mixin, "get_all_projects", side_effect=Exception("Error")
    ):
        result = projects_mixin.get_user_accessible_projects("test_user")
        assert result == []
        projects_mixin.get_all_projects.assert_called_once()
        projects_mixin.jira.get_users_with_browse_permission_to_a_project.assert_not_called()


def test_create_project_version_minimal(projects_mixin: ProjectsMixin) -> None:
    """Test create_project_version with only required fields."""
    mock_response = {"id": "201", "name": "v4.0"}
    with patch.object(
        projects_mixin, "create_version", return_value=mock_response
    ) as mock_create_version:
        result = projects_mixin.create_project_version(project_key="PROJ2", name="v4.0")
        assert result == mock_response
        mock_create_version.assert_called_once_with(
            project="PROJ2",
            name="v4.0",
            start_date=None,
            release_date=None,
            description=None,
        )


def test_create_project_version_all_fields(projects_mixin: ProjectsMixin) -> None:
    """Test create_project_version with all fields."""
    mock_response = {
        "id": "202",
        "name": "v5.0",
        "description": "Release 5.0",
        "startDate": "2025-08-01",
        "releaseDate": "2025-08-15",
    }
    with patch.object(
        projects_mixin, "create_version", return_value=mock_response
    ) as mock_create_version:
        result = projects_mixin.create_project_version(
            project_key="PROJ3",
            name="v5.0",
            start_date="2025-08-01",
            release_date="2025-08-15",
            description="Release 5.0",
        )
        assert result == mock_response
        mock_create_version.assert_called_once_with(
            project="PROJ3",
            name="v5.0",
            start_date="2025-08-01",
            release_date="2025-08-15",
            description="Release 5.0",
        )


def test_create_project_version_error(projects_mixin: ProjectsMixin) -> None:
    """Test create_project_version propagates errors."""
    with patch.object(
        projects_mixin, "create_version", side_effect=Exception("API failure")
    ):
        with pytest.raises(Exception):
            projects_mixin.create_project_version("PROJ4", "v6.0")


def test_create_project_component_minimal(projects_mixin: ProjectsMixin) -> None:
    """Test create_project_component with only required fields."""
    mock_response = {"id": "10", "name": "Backend"}
    projects_mixin.jira.create_component.return_value = mock_response

    result = projects_mixin.create_project_component("PROJ", "Backend")

    assert result == mock_response
    projects_mixin.jira.create_component.assert_called_once_with(
        {"project": "PROJ", "name": "Backend"}
    )


@pytest.mark.parametrize(
    ("is_cloud", "lead_key"),
    [(True, "leadAccountId"), (False, "leadUserName")],
)
def test_create_project_component_with_all_fields(
    projects_mixin: ProjectsMixin, is_cloud: bool, lead_key: str
) -> None:
    """Test create_project_component uses the platform-specific lead field."""
    projects_mixin.config.is_cloud = is_cloud
    projects_mixin.jira.create_component.return_value = {"id": "11"}

    projects_mixin.create_project_component(
        "PROJ",
        "API",
        description="API layer",
        lead="lead-1",
        assignee_type="COMPONENT_LEAD",
    )

    projects_mixin.jira.create_component.assert_called_once_with(
        {
            "project": "PROJ",
            "name": "API",
            "description": "API layer",
            lead_key: "lead-1",
            "assigneeType": "COMPONENT_LEAD",
        }
    )


def test_create_project_component_error(projects_mixin: ProjectsMixin) -> None:
    """Test create_project_component propagates errors."""
    projects_mixin.jira.create_component.side_effect = Exception("API failure")
    with pytest.raises(Exception, match="API failure"):
        projects_mixin.create_project_component("PROJ", "Backend")


def test_create_project_component_error_with_lead_but_not_created(
    projects_mixin: ProjectsMixin,
) -> None:
    """Original error is re-raised when Jira did not create the component."""
    projects_mixin.jira.create_component.side_effect = Exception("API failure")
    projects_mixin.jira.get_project_components.return_value = []
    with pytest.raises(Exception, match="API failure"):
        projects_mixin.create_project_component("PROJ", "API", lead="bad")


def test_create_project_component_partial_creation_with_lead(
    projects_mixin: ProjectsMixin,
) -> None:
    """A clear error is raised when Jira fails but still created the component."""
    projects_mixin.jira.create_component.side_effect = Exception("user not found")
    projects_mixin.jira.get_project_components.side_effect = [
        [],
        [{"id": "77", "name": "API"}],
    ]
    with pytest.raises(ValueError, match=r"id 77.*without the requested lead"):
        projects_mixin.create_project_component("PROJ", "API", lead="bad")


def test_create_project_component_duplicate_with_lead_keeps_original_error(
    projects_mixin: ProjectsMixin,
) -> None:
    """A pre-existing component is not mistaken for a partial creation."""
    projects_mixin.jira.create_component.side_effect = Exception("already exists")
    projects_mixin.jira.get_project_components.return_value = [
        {"id": "5", "name": "API"}
    ]
    with pytest.raises(Exception, match="already exists"):
        projects_mixin.create_project_component("PROJ", "API", lead="acct")


def test_search_projects(projects_mixin: ProjectsMixin, mock_projects: list[dict]):
    """Test search_projects returns matching projects from the picker endpoint."""
    projects_mixin.config.projects_filter = None
    projects_mixin.config.is_cloud = False
    projects_mixin.jira.get.return_value = {"projects": mock_projects}

    result = projects_mixin.search_projects("PROJ")
    assert result == mock_projects
    projects_mixin.jira.get.assert_called_once_with(
        "rest/api/2/projects/picker",
        params={"query": "PROJ", "maxResults": 20},
    )


def test_search_projects_cloud(
    projects_mixin: ProjectsMixin, mock_projects: list[dict]
):
    """Test search_projects uses Cloud project search when configured for Cloud."""
    projects_mixin.config.projects_filter = None
    projects_mixin.config.is_cloud = True
    projects_mixin.jira.get.return_value = {"values": mock_projects}

    result = projects_mixin.search_projects("PROJ")
    assert result == mock_projects
    projects_mixin.jira.get.assert_called_once_with(
        "rest/api/3/project/search",
        params={"query": "PROJ", "maxResults": 20},
    )


def test_search_projects_with_max_results(projects_mixin: ProjectsMixin):
    """Test search_projects passes max_results to the API."""
    projects_mixin.config.projects_filter = None
    projects_mixin.config.is_cloud = False
    projects_mixin.jira.get.return_value = {"projects": []}

    projects_mixin.search_projects("test", max_results=5)
    projects_mixin.jira.get.assert_called_once_with(
        "rest/api/2/projects/picker",
        params={"query": "test", "maxResults": 5},
    )


def test_search_projects_with_current_project_ids(
    projects_mixin: ProjectsMixin, mock_projects: list[dict]
):
    """Test search_projects passes currentProjectIds to the API."""
    projects_mixin.config.projects_filter = None
    projects_mixin.config.is_cloud = False
    projects_mixin.jira.get.return_value = {"projects": mock_projects}

    projects_mixin.search_projects("PROJ", current_project_ids=["10000", "10001"])
    projects_mixin.jira.get.assert_called_once_with(
        "rest/api/2/projects/picker",
        params={
            "query": "PROJ",
            "maxResults": 20,
            "currentProjectIds": "10000,10001",
        },
    )


def test_search_projects_cloud_with_current_project_ids(
    projects_mixin: ProjectsMixin, mock_projects: list[dict]
):
    """Test Cloud search_projects filters current_project_ids client-side."""
    projects_mixin.config.projects_filter = None
    projects_mixin.config.is_cloud = True
    projects_mixin.jira.get.return_value = {"values": mock_projects}

    result = projects_mixin.search_projects("PROJ", current_project_ids=["10000"])

    assert result == [mock_projects[1]]
    projects_mixin.jira.get.assert_called_once_with(
        "rest/api/3/project/search",
        params={"query": "PROJ", "maxResults": 20},
    )


def test_search_projects_with_projects_filter(
    projects_mixin: ProjectsMixin, mock_projects: list[dict]
):
    """Test search_projects respects JIRA_PROJECTS_FILTER config."""
    projects_mixin.config.is_cloud = False
    projects_mixin.jira.get.return_value = {"projects": mock_projects}
    projects_mixin.config.projects_filter = "PROJ1"

    result = projects_mixin.search_projects("PROJ")
    assert len(result) == 1
    assert result[0]["key"] == "PROJ1"


def test_search_projects_empty_results(projects_mixin: ProjectsMixin):
    """Test search_projects with no matching projects."""
    projects_mixin.config.projects_filter = None
    projects_mixin.config.is_cloud = False
    projects_mixin.jira.get.return_value = {"projects": []}

    result = projects_mixin.search_projects("nonexistent")
    assert result == []


def test_search_projects_exception(projects_mixin: ProjectsMixin):
    """Test search_projects returns empty list on API error."""
    projects_mixin.jira.get.side_effect = Exception("API error")

    result = projects_mixin.search_projects("PROJ")
    assert result == []


def test_search_projects_non_dict_response(projects_mixin: ProjectsMixin):
    """Test search_projects handles non-dict response gracefully."""
    projects_mixin.config.projects_filter = None
    projects_mixin.jira.get.return_value = "not a dict"

    result = projects_mixin.search_projects("PROJ")
    assert result == []


def test_update_project_version_single_field(projects_mixin: ProjectsMixin) -> None:
    """Test update_project_version forwards a single field change."""
    mock_response = {"id": "301", "name": "v4.0", "archived": False}
    with patch.object(
        projects_mixin, "update_version", return_value=mock_response
    ) as mock_update_version:
        result = projects_mixin.update_project_version(version_id="301", archived=False)
        assert result == mock_response
        mock_update_version.assert_called_once_with(
            version_id="301",
            name=None,
            description=None,
            start_date=None,
            release_date=None,
            archived=False,
            released=None,
        )


def test_update_project_version_all_fields(projects_mixin: ProjectsMixin) -> None:
    """Test update_project_version forwards every field when provided."""
    mock_response = {
        "id": "302",
        "name": "v5.1",
        "description": "Patched",
        "startDate": "2025-09-01",
        "releaseDate": "2025-09-15",
        "archived": True,
        "released": True,
    }
    with patch.object(
        projects_mixin, "update_version", return_value=mock_response
    ) as mock_update_version:
        result = projects_mixin.update_project_version(
            version_id="302",
            name="v5.1",
            description="Patched",
            start_date="2025-09-01",
            release_date="2025-09-15",
            archived=True,
            released=True,
        )
        assert result == mock_response
        mock_update_version.assert_called_once_with(
            version_id="302",
            name="v5.1",
            description="Patched",
            start_date="2025-09-01",
            release_date="2025-09-15",
            archived=True,
            released=True,
        )


def test_update_project_version_error(projects_mixin: ProjectsMixin) -> None:
    """Test update_project_version propagates errors from the client."""
    with patch.object(
        projects_mixin, "update_version", side_effect=Exception("API failure")
    ):
        with pytest.raises(Exception):
            projects_mixin.update_project_version("303", archived=True)
