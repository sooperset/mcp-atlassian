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


def test_bare_url_underscores_are_not_escaped(wiki: JiraPreprocessor) -> None:
    url = "https://www.linkedin.com/jobs/view/4269042500/?eBP=NON_CHARGEABLE_CHANNEL&ref_id=x"
    assert wiki.markdown_to_jira(f"Two underscores in one bare URL: {url}") == (
        f"Two underscores in one bare URL: {url}"
    )


def test_bare_url_keeps_sentence_punctuation_outside(wiki: JiraPreprocessor) -> None:
    url = "https://example.com/a_b_c"
    assert wiki.markdown_to_jira(f"See {url}.") == f"See {url}."
    assert wiki.markdown_to_jira(f"See ({url})") == f"See ({url})"


@pytest.mark.parametrize(
    ("markdown", "jira"),
    [
        ("**https://x.test/a**", "*https://x.test/a*"),
        ("*https://x.test/a*", "_https://x.test/a_"),
        ("__https://x.test/a__", "*https://x.test/a*"),
        ("_https://x.test/a_", "_https://x.test/a_"),
        ("***https://x.test/a***", "*https://x.test/a*"),
        ("**_https://x.test/a_**", "*_https://x.test/a_*"),
        ("**https://x.test/a_b**", "*https://x.test/a_b*"),
        ("**https://x.test/a.**", "*https://x.test/a.*"),
        ("**https://x.test/a**, ok", "*https://x.test/a*, ok"),
        (
            "**https://x.test/a** and *https://x.test/b*",
            "*https://x.test/a* and _https://x.test/b_",
        ),
        (
            "[**https://x.test/a**](https://x.test/b)",
            "[*https://x.test/a*|https://x.test/b]",
        ),
    ],
)
def test_bare_url_keeps_emphasis(
    wiki: JiraPreprocessor, markdown: str, jira: str
) -> None:
    assert wiki.markdown_to_jira(markdown) == jira
