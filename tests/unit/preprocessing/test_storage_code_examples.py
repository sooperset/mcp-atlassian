import pytest

from src.mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor


@pytest.fixture
def storage() -> ConfluencePreprocessor:
    return ConfluencePreprocessor("https://example.invalid/wiki")


def test_storage_keeps_code_examples(storage: ConfluencePreprocessor) -> None:
    example = "<table><tr><td>예제</td></tr></table>\n<ac:task-body>   text"
    code = f"```html\n{example}\n```"
    text = code + "\n\n| a | b |\n|---|---|\n| 1 | 2 |"
    html = storage.markdown_to_confluence_storage(text, table_layout="wide")
    assert html.count('data-layout="wide"') == 1
    assert example in html
    assert code in storage.process_html_content(html)[1]
