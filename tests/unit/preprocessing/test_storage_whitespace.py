from collections.abc import Callable
from typing import Any

import pytest

from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor
from tests.unit.preprocessing.test_linear_time import _finishes_in_budget


@pytest.fixture
def storage() -> ConfluencePreprocessor:
    return ConfluencePreprocessor("https://example.invalid/wiki")


def test_storage_long_space_run(
    storage: ConfluencePreprocessor, run_conversion: Callable[..., Any]
) -> None:
    html = "<p>A" + " \t" * 99_995 + " B</p>"
    assert len(html) == 200_000
    _, text = _finishes_in_budget(
        run_conversion, storage.process_html_content, html, seconds=2
    )
    assert text == "A B"
    assert (
        storage.process_html_content("<pre>A  \t  B</pre>")[1] == "```\nA  \t  B\n```"
    )
