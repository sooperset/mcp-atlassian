"""jira_to_markdown reads +text+ as inserted text only on word boundaries."""

import pytest

from src.mcp_atlassian.preprocessing.jira import JiraPreprocessor


@pytest.fixture
def jira() -> JiraPreprocessor:
    return JiraPreprocessor()


def test_two_keyboard_shortcuts_keep_their_plus_signs(jira: JiraPreprocessor) -> None:
    text = "Search the job ID (Ctrl+F, or Cmd+F on a Mac)."
    assert jira.jira_to_markdown(text) == text


def test_inserted_text_on_word_boundaries_is_still_converted(
    jira: JiraPreprocessor,
) -> None:
    assert jira.jira_to_markdown("This is +new+ text") == "This is <ins>new</ins> text"
    assert jira.jira_to_markdown("(+new+)") == "(<ins>new</ins>)"


def test_plus_inside_a_word_is_not_inserted_text(jira: JiraPreprocessor) -> None:
    assert jira.jira_to_markdown("a+b+c") == "a+b+c"
    assert jira.jira_to_markdown("Ctrl+F and Ctrl+F") == "Ctrl+F and Ctrl+F"
