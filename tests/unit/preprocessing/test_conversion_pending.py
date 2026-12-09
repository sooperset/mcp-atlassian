"""Pending conversion checks: growth at twice the size, and storage output.

The growth cases follow ``test_linear_time.test_conversion_time_grows_linearly``:
each input is converted at ``k`` and ``2 * k`` in a child process, and linear
work takes about twice as long at twice the size.
"""

import subprocess
import sys

import pytest

_GROWTH_SCRIPT = """
import logging, sys, time
logging.disable(logging.CRITICAL)
from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor
from mcp_atlassian.preprocessing.jira import JiraPreprocessor

confluence = ConfluencePreprocessor(base_url="https://example.invalid/wiki")
jira = JiraPreprocessor(base_url="https://jira.example.invalid")
call = {
    "conf_write": confluence.markdown_to_confluence_storage,
    "jira_read": jira.clean_jira_text,
    "jira_write": jira.markdown_to_jira,
}[sys.argv[1]]
make = eval("lambda k: " + sys.argv[2])

def best(k):
    value = make(k)
    times = []
    for _ in range(2):
        start = time.perf_counter()
        call(value)
        times.append(time.perf_counter() - start)
    return min(times)

print(best(int(sys.argv[3])), best(2 * int(sys.argv[3])))
"""

GROWTH_RATIO_LIMIT = 2.5
GROWTH_NOISE_SECONDS = 0.1
GROWTH_MAX_SECONDS = 2.0


def _assert_grows_linearly(entry: str, expression: str, k: int) -> None:
    result = subprocess.run(
        [sys.executable, "-c", _GROWTH_SCRIPT, entry, expression, str(k)],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    small, large = map(float, result.stdout.split())
    assert large < GROWTH_MAX_SECONDS, (small, large)
    assert large < GROWTH_NOISE_SECONDS or large < GROWTH_RATIO_LIMIT * small, (
        small,
        large,
    )


_PENDING_GROWTH_CASES = {
    "md_closed_bracket_runs": ("conf_write", "'[' * k + 'a' * 20 + ']' * k", 800),
    "md_list_scan_after_blank_lines": ("jira_write", "'\\n' * k + '9' * k", 12000),
}
_PENDING_GROWTH_XFAIL = {"md_list_scan_after_blank_lines"}


@pytest.mark.parametrize(
    ("entry", "expression", "k"),
    [
        pytest.param(
            *case,
            id=name,
            marks=(
                [pytest.mark.xfail(strict=True, reason="pending fix")]
                if name in _PENDING_GROWTH_XFAIL
                else []
            ),
        )
        for name, case in _PENDING_GROWTH_CASES.items()
    ],
)
def test_pending_conversion_time_grows_linearly(
    entry: str, expression: str, k: int
) -> None:
    _assert_grows_linearly(entry, expression, k)


_JIRA_READ_GROWTH_CASES = {
    "inline_code_openers": ("jira_read", "'{{' * k", 16000),
    "wiki_link_openers": ("jira_read", "'[a|' * k", 16000),
    "panel_openers": ("jira_read", "'{panel:' * k", 16000),
    "color_openers": ("jira_read", "'{color:' * k", 16000),
}


@pytest.mark.parametrize(
    ("entry", "expression", "k"),
    list(_JIRA_READ_GROWTH_CASES.values()),
    ids=list(_JIRA_READ_GROWTH_CASES),
)
def test_jira_read_conversion_time_grows_linearly(
    entry: str, expression: str, k: int
) -> None:
    _assert_grows_linearly(entry, expression, k)
