"""First response and status durations from an issue's transition history."""

from datetime import datetime, timezone
from unittest.mock import patch

import pytest

from src.mcp_atlassian.jira import JiraFetcher
from src.mcp_atlassian.jira.config import SLAConfig
from src.mcp_atlassian.models.jira.metrics import (
    IssueDatesResponse,
    StatusChangeEntry,
    StatusTimeSummary,
)


def test_sla_counts_working_time_and_repeated_visits(jira_fetcher: JiraFetcher) -> None:
    jira_fetcher.config.sla_config = SLAConfig(
        default_metrics=["first_response_time", "time_in_status"],
        working_hours_only=True,
    )
    friday = datetime(2024, 1, 5, 16, tzinfo=timezone.utc)
    monday = datetime(2024, 1, 8, 10, tzinfo=timezone.utc)
    reopened = monday.replace(hour=11)
    dates = IssueDatesResponse(
        issue_key="TEAM-1",
        created=friday,
        updated=reopened,
        current_status="Open",
        status_changes=[
            StatusChangeEntry(status="Open", entered_at=friday, exited_at=monday),
            StatusChangeEntry(
                status="Active",
                entered_at=monday,
                exited_at=reopened,
                transitioned_by="Lee",
            ),
            StatusChangeEntry(status="Open", entered_at=reopened),
        ],
        status_summary=[
            StatusTimeSummary(
                status="Active",
                total_duration_minutes=60,
                total_duration_formatted="1h",
                visit_count=1,
            ),
            StatusTimeSummary(
                status="Open",
                total_duration_minutes=4020,
                total_duration_formatted="67h",
                visit_count=2,
            ),
        ],
    )
    with (
        patch.object(jira_fetcher, "get_issue_dates", return_value=dates),
        patch("mcp_atlassian.jira.sla.datetime", wraps=datetime) as clock,
    ):
        clock.now.return_value = monday.replace(hour=12)
        result = jira_fetcher.get_issue_sla("TEAM-1", include_raw_dates=True)
    response = result.metrics.first_response_time
    assert response is not None
    assert response.calculated and response.response_type == "transition"
    assert response.value_minutes == 120
    times = result.metrics.time_in_status
    assert times is not None
    assert times.total_minutes == 240
    assert [
        (s.status, s.value_minutes, s.visit_count, s.percentage) for s in times.statuses
    ] == [("Open", 180, 2, 75), ("Active", 60, 1, 25)]
    assert result.raw_dates is not None
    assert result.raw_dates["status_changes"] == [
        {
            "status": "Open",
            "entered_at": friday.isoformat(),
            "exited_at": monday.isoformat(),
        },
        {
            "status": "Active",
            "entered_at": monday.isoformat(),
            "exited_at": reopened.isoformat(),
            "transitioned_by": "Lee",
        },
        {"status": "Open", "entered_at": reopened.isoformat()},
    ]


@pytest.mark.parametrize("missing", ["created", "history", "transition"])
def test_missing_first_transition_is_not_a_zero_minute_response(
    jira_fetcher: JiraFetcher, missing: str
) -> None:
    created = datetime(2024, 1, 5, 16, tzinfo=timezone.utc)
    dates = IssueDatesResponse(
        issue_key="TEAM-1",
        created=None if missing == "created" else created,
        status_changes=[]
        if missing == "history"
        else [StatusChangeEntry(status="Open", entered_at=created)],
    )
    with patch.object(jira_fetcher, "get_issue_dates", return_value=dates):
        result = jira_fetcher.get_issue_sla(
            "TEAM-1", metrics=["first_response_time", "time_in_status"]
        )
    assert result.metrics.first_response_time is not None
    assert result.metrics.time_in_status is not None
    assert result.metrics.first_response_time.calculated is False
    assert result.metrics.time_in_status.statuses == []
    assert result.raw_dates is None
