import pytest

from src.mcp_atlassian.preprocessing.jira import JiraPreprocessor


@pytest.fixture
def wiki() -> JiraPreprocessor:
    return JiraPreprocessor()


def test_windows_wiki_round_trip(wiki: JiraPreprocessor) -> None:
    markdown = "|열|\n|---|\n|値|\n\n```python\n# 예제😀\n```"
    jira = "||열||\n|値|\n\n{code:python}\n# 예제😀\n{code}"
    assert wiki.markdown_to_jira(markdown.replace("\n", "\r\n")) == jira
    assert wiki.jira_to_markdown(jira.replace("\n", "\r\n")) == markdown
