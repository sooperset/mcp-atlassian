"Tests for the date utility functions."

import pytest

from mcp_atlassian.utils import parse_date


def test_parse_date_invalid_input():
    """Test that parse_date returns an empty string for invalid dates."""
    with pytest.raises(ValueError):
        parse_date("invalid")


def test_parse_date_valid():
    """Test that parse_date returns the correct date for valid dates."""
    assert str(parse_date("2021-01-01")) == "2021-01-01 00:00:00"


def test_parse_date_epoch_as_str():
    """Test that parse_date returns the correct date for epoch timestamps as str."""
    assert str(parse_date("1612156800000")) == "2021-02-01 05:20:00+00:00"


def test_parse_date_epoch_as_int():
    """Test that parse_date returns the correct date for epoch timestamps as int."""
    assert str(parse_date(1612156800000)) == "2021-02-01 05:20:00+00:00"


def test_parse_date_iso8601():
    """Test that parse_date returns the correct date for ISO 8601."""
    assert str(parse_date("2021-01-01T00:00:00Z")) == "2021-01-01 00:00:00+00:00"


def test_parse_date_rfc3339():
    """Test that parse_date returns the correct date for RFC 3339."""
    assert (
        str(parse_date("1937-01-01T12:00:27.87+00:20"))
        == "1937-01-01 12:00:27.870000+00:20"
    )


@pytest.mark.parametrize(
    ("timestamp_ms", "expected"),
    [
        (-62135596800000, "0001-01-01T00:00:00+00:00"),
        ("253402300799999", "9999-12-31T23:59:59.999000+00:00"),
    ],
    ids=["min", "max"],
)
def test_parse_date_timestamp_boundaries(
    timestamp_ms: str | int, expected: str
) -> None:
    """Test that minimum and maximum valid timestamps are handled correctly.

    This is a regression test for issue #916 (Python 3.14 PyTime_t overflow).
    The supported timestamp range is -62135596800000 (year 1) through
    253402300799999 (year 9999), in milliseconds since the Unix epoch.
    Both boundaries must retain the exact milliseconds and UTC timezone,
    independently of platform timestamp conversion limits.
    """
    result = parse_date(timestamp_ms)
    assert result is not None
    assert result.isoformat() == expected


@pytest.mark.parametrize(
    "timestamp_ms",
    [-62135596800001, "253402300800000"],
    ids=["below-min", "above-max"],
)
def test_parse_date_timestamp_overflow_returns_none(
    timestamp_ms: str | int,
) -> None:
    """Test that timestamps outside years 1-9999 return None, not crashes.

    This is a regression test for issue #916 (Python 3.14 PyTime_t overflow).
    Timestamps one millisecond before year 1 or after year 9999 should
    return None gracefully instead of raising when datetime arithmetic
    exceeds Python's supported range.
    """
    result = parse_date(timestamp_ms)
    assert result is None


def test_parse_date_huge_timestamp_returns_none() -> None:
    """Test that extremely large timestamps don't crash with PyTime_t overflow.

    This is a regression test for issue #916 (Python 3.14 PyTime_t overflow).
    Very large timestamps should return None gracefully.
    """
    result = parse_date("99999999999999999")
    assert result is None


@pytest.mark.parametrize(
    "input_val",
    [
        "9999-12-31T23:59:59.000+0000",  # Year 9999 sentinel (ISO)
        "9999-12-31T23:59:59.999+0000",  # Year 9999 sentinel variant
    ],
    ids=["year_9999_sentinel", "year_9999_sentinel_variant"],
)
def test_parse_date_iso_overflow_returns_none(input_val: str) -> None:
    """Regression test for #1033: ISO sentinel dates must not crash.

    On Windows, dateutil.parser.parse raises OverflowError for year 9999
    sentinel dates because the resulting timestamp exceeds C _PyTime_t.
    parse_date should return None gracefully instead of propagating the error.
    """
    from unittest.mock import patch

    # Simulate the Windows OverflowError that dateutil raises for year 9999
    with patch(
        "mcp_atlassian.utils.date.dateutil.parser.parse",
        side_effect=OverflowError("timestamp too large to convert to C _PyTime_t"),
    ):
        result = parse_date(input_val)
        assert result is None


def test_parse_date_iso_oserror_returns_none() -> None:
    """Regression test for #1033: OSError from dateutil must not crash.

    On some platforms, dateutil.parser.parse can raise OSError for dates
    that cannot be represented. parse_date should return None gracefully.
    """
    from unittest.mock import patch

    with patch(
        "mcp_atlassian.utils.date.dateutil.parser.parse",
        side_effect=OSError("timestamp out of range for platform time_t"),
    ):
        result = parse_date("9999-12-31T23:59:59.000+0000")
        assert result is None
