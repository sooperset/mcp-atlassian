"""Custom arrays use the item schema supplied by the project."""

from unittest.mock import MagicMock

import pytest

from src.mcp_atlassian.jira import JiraFetcher


@pytest.mark.parametrize(
    ("items", "raw", "expected"),
    [
        ("option", " Gold, , Silver ", [{"value": "Gold"}, {"value": "Silver"}]),
        ("option", ["Gold", {"id": "7"}], [{"value": "Gold"}, {"id": "7"}]),
        ("option", None, None),
        ("version", ["v1", {"id": "3"}], [{"name": "v1"}, {"id": "3"}]),
        ("component", ["Backend"], [{"name": "Backend"}]),
        ("component", None, None),
        ("string", ["Red", "Blue"], ["Red", "Blue"]),
    ],
)
def test_format_custom_array(
    mock_atlassian_jira: MagicMock,
    jira_fetcher: JiraFetcher,
    items: str,
    raw: object,
    expected: object,
) -> None:
    mock_atlassian_jira.get_all_fields.return_value = [
        {
            "id": "customfield_42",
            "name": "Targets",
            "schema": {"type": "array", "items": items},
        }
    ]
    assert jira_fetcher.format_field_value("customfield_42", raw) == expected
