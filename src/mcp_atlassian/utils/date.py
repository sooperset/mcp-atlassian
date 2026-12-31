"""Utility functions for date operations."""

import logging
from datetime import datetime, timedelta, timezone

import dateutil.parser

logger = logging.getLogger("mcp-atlassian")


def parse_date(date_str: str | int | None) -> datetime | None:
    """
    Parse a date string from any format to a datetime object for type consistency.

    The input string `date_str` accepts:
    - None
    - Epoch timestamp (only contains digits and is in milliseconds)
    - Other formats supported by `dateutil.parser` (ISO 8601, RFC 3339, etc.)

    Args:
        date_str: Date string

    Returns:
        Parsed date object or None if date_str is None / empty string / invalid.
        Returns None for timestamps out of Python datetime range (year 1-9999).
    """

    # Zero milliseconds is the Unix epoch. Keep False distinct from integer 0.
    if not date_str and type(date_str) is not int:
        return None
    if isinstance(date_str, int) or date_str.isdigit():
        try:
            # The Windows CRT cannot convert Jira's year-9999 sentinel.
            return datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(
                milliseconds=int(date_str)
            )
        except (OverflowError, ValueError) as e:
            logger.warning(
                f"Failed to parse timestamp {date_str}: {e}. Returning None."
            )
            return None
    try:
        return dateutil.parser.parse(date_str)
    except (ValueError, TypeError) as e:
        # If date parsing fails, raise ValueError to match expected behavior
        msg = f"Invalid date format: {date_str}"
        logger.warning(f"Failed to parse date string '{date_str}': {e}.")
        raise ValueError(msg) from e
    except (OverflowError, OSError) as e:
        # On Windows, sentinel dates (year 9999) raise OverflowError/OSError
        # because the timestamp exceeds C _PyTime_t limits
        logger.warning(
            f"Date '{date_str}' overflows platform limits: {e}. Returning None."
        )
        return None
