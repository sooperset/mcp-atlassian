"""Check how the Jira operation tests report failures without a live instance."""

from unittest.mock import Mock, patch

import pytest
import requests

from tests.e2e import test_jira_dc_operations as dc
from tests.e2e.cloud import test_jira_cloud_operations as cloud


@pytest.mark.parametrize(
    ("case", "method", "route"),
    [
        (cloud.TestJiraCloudVersionOperations(), "delete", "/rest/api/3/version/42"),
        (
            dc.TestJiraDCVersionOperations(),
            "post",
            "/rest/api/2/version/42/removeAndSwap",
        ),
    ],
)
def test_version_cleanup_is_separate_from_assertions(
    case: cloud.TestJiraCloudVersionOperations | dc.TestJiraDCVersionOperations,
    method: str,
    route: str,
) -> None:
    jira = Mock()
    jira.create_project_version.return_value = {"id": "42", "name": "unexpected"}
    instance = Mock(project_key="T", jira_url="https://jira.invalid")
    request = Mock()
    with patch.object(
        requests, method, side_effect=requests.ConnectionError
    ) as cleanup:
        with pytest.raises(AssertionError):
            case.test_create_and_update_project_version(jira, instance, request)
        cleanup.assert_not_called()
        request.addfinalizer.assert_called_once()
        with pytest.raises(requests.ConnectionError):
            request.addfinalizer.call_args.args[0]()
        assert cleanup.call_args.args[0] == instance.jira_url + route


@pytest.mark.parametrize(
    "error",
    [
        RuntimeError("unexpected failure"),
        ValueError("missing issue key"),
        ValueError("Could not parse issue type response"),
        ValueError("Invalid issue type and missing parent"),
        requests.HTTPError("server unavailable"),
        requests.HTTPError("Invalid issue type"),
        requests.HTTPError(
            "Multiple validation failures",
            response=Mock(
                status_code=400,
                json=Mock(
                    return_value={"errors": {"issuetype": "Bad", "parent": "Bad"}}
                ),
            ),
        ),
        requests.HTTPError("Invalid issue type", response=Mock(status_code=503)),
    ],
)
def test_subtask_creation_reports_unrelated_failures(error: Exception) -> None:
    jira = Mock()
    jira.create_issue.side_effect = [Mock(key="T-1"), error]
    with pytest.raises(type(error), match=str(error)):
        cloud.TestJiraCloudSubtask().test_create_subtask(
            jira, Mock(project_key="T"), Mock()
        )
    assert jira.create_issue.call_count == 2


@pytest.mark.parametrize(
    "error",
    [
        ValueError("Invalid issue type"),
        requests.HTTPError(
            "Bad Request",
            response=Mock(
                status_code=400,
                json=Mock(return_value={"errors": {"issuetype": "Unknown"}}),
            ),
        ),
    ],
)
def test_subtask_creation_retries_an_unknown_issue_type(error: Exception) -> None:
    jira = Mock()
    jira.create_issue.side_effect = [
        Mock(key="T-1"),
        error,
        Mock(key="T-2"),
    ]
    tracker = Mock()
    cloud.TestJiraCloudSubtask().test_create_subtask(
        jira, Mock(project_key="T"), tracker
    )
    assert jira.create_issue.call_args.kwargs["issue_type"] == "Sub-task"
    tracker.add_jira_issue.assert_called_with("T-2")
