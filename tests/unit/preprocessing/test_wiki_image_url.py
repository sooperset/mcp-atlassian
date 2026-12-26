import pytest

from src.mcp_atlassian.preprocessing.jira import JiraPreprocessor


@pytest.fixture
def wiki() -> JiraPreprocessor:
    return JiraPreprocessor()


@pytest.mark.parametrize("alt", ["", "도표😀"])
def test_image_url_with_parentheses(wiki: JiraPreprocessor, alt: str) -> None:
    url = "https://img.invalid/a(b(c)d)e.png"
    markdown = f"![{alt}]({url})"
    image = f"!{url}|alt={alt}!" if alt else f"!{url}!"
    assert wiki.markdown_to_jira(markdown) == image
    assert wiki.jira_to_markdown(image) == markdown
