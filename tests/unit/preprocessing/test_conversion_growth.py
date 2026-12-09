"""Conversion growth checks at four times the size.

Each input is converted at ``k`` and ``4 * k`` in a child process, five
times each in alternation, keeping the best run at each size. Linear work takes about four times as
long at four times the size and quadratic work sixteen times, so a limit of
eight leaves a factor of two on either side. That margin keeps the check
steady on runners faster or busier than a developer machine, where a short
small run makes a ratio limit of 2.5 at twice the size too tight.
"""

import subprocess
import sys

import pytest

#: ``large / small`` above this fails: halfway, on a log scale, between
#: linear (4) and quadratic (16) growth.
GROWTH_RATIO_LIMIT = 8.0
#: A large run shorter than this passes; such times are mostly noise.
GROWTH_NOISE_SECONDS = 0.2
#: A large run longer than this fails, however it grew.
GROWTH_MAX_SECONDS = 6.0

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
cap = float(sys.argv[4])

def timed(value):
    start = time.perf_counter()
    call(value)
    return time.perf_counter() - start

# Small and large runs alternate, so a burst of load on the machine
# reaches both sizes rather than only one of them.
k = int(sys.argv[3])
small_value, large_value = make(k), make(4 * k)
small, large = [], []
for _ in range(5):
    small.append(timed(small_value))
    if small[-1] * 4 > cap:
        large.append(float("inf"))
        break
    large.append(timed(large_value))
print(min(small), min(large))
"""


def _assert_grows_linearly(entry: str, expression: str, k: int) -> None:
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-c",
                _GROWTH_SCRIPT,
                entry,
                expression,
                str(k),
                str(GROWTH_MAX_SECONDS),
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"conversion at k={k} ran longer than 120 s")
    small, large = map(float, result.stdout.split())
    assert large < GROWTH_MAX_SECONDS, (small, large)
    assert large < GROWTH_NOISE_SECONDS or large < GROWTH_RATIO_LIMIT * small, (
        small,
        large,
    )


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
}


@pytest.mark.parametrize(
    ("entry", "expression", "k"),
    list(_MORE_GROWTH_CASES.values()),
    ids=list(_MORE_GROWTH_CASES),
)
def test_more_conversion_time_grows_linearly(
    entry: str, expression: str, k: int
) -> None:
    _assert_grows_linearly(entry, expression, k)


_JIRA_READ_GROWTH_CASES = {
    "inline_code_openers": ("jira_read", "'{{' * k", 320000),
    "wiki_link_openers": ("jira_read", "'[a|' * k", 160000),
    "panel_openers": ("jira_read", "'{panel:' * k", 320000),
    "color_openers": ("jira_read", "'{color:' * k", 320000),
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
