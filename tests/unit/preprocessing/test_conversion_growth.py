"""More conversion growth checks, measured as in ``test_linear_time``."""

from collections.abc import Callable

import pytest

from tests.unit.preprocessing.test_linear_time import assert_grows_linearly

_MORE_GROWTH_CASES = {
    # Each nested link copies its text, a memory copy that grows with the
    # square of the depth but with a small factor. It shows from about
    # k = 32000, so this case stays below that.
    "md_closed_bracket_runs": ("conf_write", "'[' * k + 'a' * 20 + ']' * k", 8000),
    "md_list_scan_after_blank_lines": (
        "jira_write",
        "'a' + '\\n' * k + '9' * k",
        100000,
    ),
    # Quadratic growth before #1886 shows only at tens of thousands of tables.
    "md_many_tables": ("jira_write", "'|a|\\n|-|\\nx\\n' * k", 20000),
}


@pytest.mark.parametrize(
    ("entry", "expression", "k"),
    list(_MORE_GROWTH_CASES.values()),
    ids=list(_MORE_GROWTH_CASES),
)
def test_more_conversion_time_grows_linearly(
    entry: str,
    expression: str,
    k: int,
    run_conversion: Callable[..., tuple[float, float]],
) -> None:
    assert_grows_linearly(entry, expression, k, run_conversion)


_JIRA_READ_GROWTH_CASES = {
    "inline_code_openers": ("jira_read", "'{{' * k", 320000),
    "wiki_link_openers": ("jira_read", "'[a|' * k", 160000),
    "panel_openers": ("jira_read", "'{panel:' * k", 320000),
    "color_openers": ("jira_read", "'{color:' * k", 320000),
    "emphasis_openers": ("jira_read", "'*a ' * k", 80000),
    "emphasis_openers_before_one_closer": ("jira_read", "'*a ' * k + 'a*'", 80000),
}


@pytest.mark.parametrize(
    ("entry", "expression", "k"),
    list(_JIRA_READ_GROWTH_CASES.values()),
    ids=list(_JIRA_READ_GROWTH_CASES),
)
def test_jira_read_conversion_time_grows_linearly(
    entry: str,
    expression: str,
    k: int,
    run_conversion: Callable[..., tuple[float, float]],
) -> None:
    assert_grows_linearly(entry, expression, k, run_conversion)
