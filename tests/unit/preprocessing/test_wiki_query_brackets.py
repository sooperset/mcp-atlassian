import pytest

from src.mcp_atlassian.preprocessing.jira import JiraPreprocessor


@pytest.fixture
def wiki() -> JiraPreprocessor:
    return JiraPreprocessor()


def test_wiki_link_query_brackets(wiki: JiraPreprocessor) -> None:
    text = (
        "[문서](https://example.invalid/a?f[x]=1&f[y]=2) and [other](https://b.invalid)"
    )
    encoded = wiki.markdown_to_jira(text)
    assert wiki.jira_to_markdown(encoded) == text
