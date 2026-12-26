import pytest

from src.mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor
from tests.unit.preprocessing.test_linear_time import _time_budget
from tests.utils.timing import budget


@pytest.fixture
def storage() -> ConfluencePreprocessor:
    return ConfluencePreprocessor("https://example.invalid/wiki")


def test_storage_long_space_run(storage: ConfluencePreprocessor) -> None:
    html = "<p>A" + " \t" * 99_995 + " B</p>"
    assert len(html) == 200_000
    with _time_budget(budget(2, 20)):
        assert storage.process_html_content(html)[1] == "A B"
    assert (
        storage.process_html_content("<pre>A  \t  B</pre>")[1] == "```\nA  \t  B\n```"
    )
