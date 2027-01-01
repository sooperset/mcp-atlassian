import pytest

from src.mcp_atlassian.preprocessing.jira import JiraPreprocessor


@pytest.fixture
def wiki() -> JiraPreprocessor:
    return JiraPreprocessor()


@pytest.mark.parametrize("literal", [r"\*한글\*", r"\*\*😀\*\*", r"\_file\_"])
def test_escaped_emphasis(wiki: JiraPreprocessor, literal: str) -> None:
    text = f"{literal} and **重要**"
    encoded = wiki.markdown_to_jira(text)
    assert encoded == f"{literal} and *重要*"
    assert wiki.jira_to_markdown(encoded) == text


def test_even_backslashes_allow_emphasis(wiki: JiraPreprocessor) -> None:
    assert wiki.markdown_to_jira(r"\\*word*") == r"\\_word_"


def test_plus_signs_in_keyboard_shortcuts_are_not_inserted_text(
    wiki: JiraPreprocessor,
) -> None:
    text = "Search the page for the job ID (Ctrl+F, or Cmd+F on a Mac)."
    assert wiki.jira_to_markdown(text) == text


def test_inserted_text_on_word_boundaries_is_still_converted(
    wiki: JiraPreprocessor,
) -> None:
    assert wiki.jira_to_markdown("This is +new+ text") == "This is <ins>new</ins> text"
    assert wiki.jira_to_markdown("+all new+") == "<ins>all new</ins>"
