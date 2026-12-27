import pytest

from src.mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor


@pytest.fixture
def storage() -> ConfluencePreprocessor:
    return ConfluencePreprocessor("https://example.invalid/wiki")


def test_storage_code_in_table(storage: ConfluencePreprocessor) -> None:
    html = (
        "<table><tr><th>A</th><th>B</th></tr><tr><td>1</td><td>"
        '<ac:structured-macro ac:name="code"><ac:plain-text-body>'
        "<![CDATA[가|나\r\n😀]]></ac:plain-text-body></ac:structured-macro>"
        "</td></tr></table>"
    )
    assert storage.process_html_content(html)[1].splitlines() == [
        "| A | B |",
        "| --- | --- |",
        r"| 1 | ``` 가\|나 😀 ``` |",
    ]
