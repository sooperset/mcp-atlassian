"""Utility functions specific to Jira operations."""

import logging
import re

from .constants import RESERVED_JQL_WORDS

logger = logging.getLogger(__name__)


def _escape_jql_literal(value: str) -> str:
    """Escape backslashes then double quotes for embedding in a JQL string."""
    return value.replace("\\", "\\\\").replace('"', '\\"')


def quote_jql_string_literal(value: str) -> str:
    """Quote and escape a value for use as a JQL string literal.

    Unlike :func:`quote_jql_identifier_if_needed`, this always wraps the
    value in double quotes rather than leaving a "safe-looking" value bare.
    Use it where the surrounding JQL already requires a quoted string
    literal regardless of content — a function argument (e.g.
    ``issuesScopedToEpic("...")``) or a field comparison the caller always
    quoted (e.g. ``"Epic Link" = "..."``) — so the quoting itself must not
    change, only the escaping of a value that might contain a stray ``"``
    or ``\\``.

    Args:
        value: The raw string to embed (e.g. an epic key).

    Returns:
        The value wrapped in double quotes with internal quotes/backslashes
        escaped.
    """
    return f'"{_escape_jql_literal(value)}"'


def quote_jql_identifier_if_needed(identifier: str) -> str:
    """Quotes a Jira identifier for safe use in JQL literals if required.

    Handles:
    - Identifiers matching reserved JQL words (case-insensitive).
    - Identifiers starting with a number.
    - Escapes internal quotes ('"') and backslashes ('\\') within the identifier
      before quoting.

    Args:
        identifier: The identifier string (e.g., project key).

    Returns:
        The identifier, correctly quoted and escaped if necessary,
        otherwise the original identifier.
    """
    needs_quoting = False
    identifier_lower = identifier.lower()

    # Rule 1: Is a reserved word (case-insensitive check)
    if identifier_lower in RESERVED_JQL_WORDS:
        needs_quoting = True
        logger.debug(f"Identifier '{identifier}' needs quoting (reserved word).")

    # Rule 2: Starts with a number
    elif identifier and identifier[0].isdigit():
        needs_quoting = True
        logger.debug(f"Identifier '{identifier}' needs quoting (starts with digit).")

    # Rule 3: Only plain identifier characters are safe without quotes. Quoting
    # everything else keeps whitespace and JQL operators inside one literal.
    elif not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", identifier):
        needs_quoting = True
        logger.debug(f"Identifier '{identifier}' needs quoting (contains JQL syntax).")

    if needs_quoting:
        quoted_escaped = f'"{_escape_jql_literal(identifier)}"'
        logger.debug(f"Quoted and escaped identifier: {quoted_escaped}")
        return quoted_escaped
    else:
        logger.debug(f"Identifier '{identifier}' does not need quoting.")
        return identifier


def sanitize_jql_reserved_words(jql: str | None) -> str | None:
    """Sanitize JQL by quoting reserved words used as project key values.

    Scans for ``project = VALUE`` and ``project IN (...)`` patterns in the JQL
    string and quotes any unquoted values that are JQL reserved words.

    String literals (content inside double quotes) are left untouched so that
    patterns like ``summary ~ "project = IF"`` are not modified.

    Args:
        jql: Raw JQL query string, or None.

    Returns:
        The sanitized JQL string with reserved project key values quoted,
        or the original value if no changes were needed.
    """
    if not jql:
        return jql

    # Use regex alternation so the engine consumes quoted strings before
    # attempting to match project patterns. This prevents modifying content
    # inside string literals and correctly handles quoted values within
    # IN (...) clauses. A quote or list that is never closed matches to the end
    # of the text, so no later position scans the same text again.
    _pattern = re.compile(
        # group 1: double-quoted string — consume and skip
        r"""("(?:[^"\\]|\\.)*(?:"|\\?\Z))"""
        # group 2: single-quoted string — consume and skip
        r"|('(?:[^'\\]|\\.)*(?:'|\\?\Z))"
        # groups 3,4: project =/!= VALUE
        r"|((?<![\w.-])project\s*(?:!=|=)\s*)(\w+(?:-\w+)*)"
        # groups 5,6,7: project [NOT] IN (...)
        r"|((?<![\w.-])project\s+(?:NOT\s+)?IN\s*\()"
        r"""((?:"(?:[^"\\]|\\.)*(?:"|\\?\Z)|'(?:[^'\\]|\\.)*(?:'|\\?\Z)|[^)"'])*)(\)|\Z)""",
        re.IGNORECASE | re.DOTALL,
    )

    def _replacer(m: re.Match[str]) -> str:
        if m.group(1) or m.group(2):  # quoted string — pass through unchanged
            return m.group(0)
        if m.group(3):  # project = VALUE
            return m.group(3) + _quote_if_reserved(m.group(4))
        if m.group(5) and not m.group(7):  # unclosed list: leave it to Jira
            return m.group(0)
        if m.group(5):  # project [NOT] IN (...)
            return m.group(5) + _quote_in_list_values(m.group(6)) + ")"
        return m.group(0)  # pragma: no cover

    return _pattern.sub(_replacer, jql)


# JQL keywords that are valid bare values. ``project != EMPTY`` must stay a
# keyword, because quoting it turns it into a project named "EMPTY".
_JQL_VALUE_KEYWORDS = frozenset({"empty", "null"})


def _quote_if_reserved(value: str) -> str:
    """Quote a single identifier value if it's a JQL reserved word."""
    lowered = value.lower()
    if lowered in _JQL_VALUE_KEYWORDS:
        return value
    if lowered in RESERVED_JQL_WORDS:
        return f'"{value}"'
    return value


def _quote_in_list_values(values_str: str) -> str:
    """Quote reserved words within an IN (...) value list.

    Handles already-quoted values by leaving them untouched.
    """
    # Match each token: double-quoted, single-quoted, or unquoted identifier
    token_pattern = re.compile(
        r"""("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\w+(?:-\w+)*)"""
    )

    def replace_token(m: re.Match[str]) -> str:
        token = m.group(0)
        # Already quoted (single or double) → leave as is
        if token.startswith('"') or token.startswith("'"):
            return token
        return _quote_if_reserved(token)

    return token_pattern.sub(replace_token, values_str)
