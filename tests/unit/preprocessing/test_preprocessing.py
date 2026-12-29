import re
import threading
from unittest.mock import MagicMock

import pytest
from md2conf.markdown import markdown_to_html as md2conf_markdown_to_html

from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor, _DequeBlocks
from mcp_atlassian.preprocessing.confluence import (
    markdown_to_html as confluence_markdown_to_html,
)
from mcp_atlassian.preprocessing.jira import JiraPreprocessor
from tests.fixtures.confluence_mocks import MOCK_COMMENTS_RESPONSE, MOCK_PAGE_RESPONSE
from tests.fixtures.jira_mocks import MOCK_JIRA_ISSUE_RESPONSE
from tests.utils.mocks import MockConfluenceClient


@pytest.fixture
def preprocessor_with_jira():
    return JiraPreprocessor(base_url="https://example.atlassian.net")


@pytest.fixture
def preprocessor_with_jira_markup_translation_disabled():
    return JiraPreprocessor(
        base_url="https://example.atlassian.net", disable_translation=True
    )


@pytest.fixture
def preprocessor_with_confluence():
    return ConfluencePreprocessor(base_url="https://example.atlassian.net")


def test_init():
    """Test JiraPreprocessor initialization."""
    processor = JiraPreprocessor("https://example.atlassian.net/")
    assert processor.base_url == "https://example.atlassian.net"


def test_process_confluence_page_content(preprocessor_with_confluence):
    """Test processing Confluence page content using mock data."""
    html_content = MOCK_PAGE_RESPONSE["body"]["storage"]["value"]
    processed_html, processed_markdown = (
        preprocessor_with_confluence.process_html_content(
            html_content, confluence_client=MockConfluenceClient()
        )
    )

    # Verify user mention is processed
    assert "@Test User user123" in processed_markdown

    # Verify basic HTML elements are converted
    assert "Date" in processed_markdown
    assert "Goals" in processed_markdown
    assert "Example goal" in processed_markdown


def test_process_confluence_comment_content(preprocessor_with_confluence):
    """Test processing Confluence comment content using mock data."""
    html_content = MOCK_COMMENTS_RESPONSE["results"][0]["body"]["view"]["value"]
    processed_html, processed_markdown = (
        preprocessor_with_confluence.process_html_content(
            html_content, confluence_client=MockConfluenceClient()
        )
    )

    assert "Comment content here" in processed_markdown


def test_clean_jira_issue_content(preprocessor_with_jira):
    """Test cleaning Jira issue content using mock data."""
    description = MOCK_JIRA_ISSUE_RESPONSE["fields"]["description"]
    cleaned_text = preprocessor_with_jira.clean_jira_text(description)

    assert "test issue description" in cleaned_text.lower()

    # Test comment cleaning
    comment = MOCK_JIRA_ISSUE_RESPONSE["fields"]["comment"]["comments"][0]["body"]
    cleaned_comment = preprocessor_with_jira.clean_jira_text(comment)

    assert "test comment" in cleaned_comment.lower()


def test_process_html_content_basic(preprocessor_with_confluence):
    """Test basic HTML content processing."""
    html = "<p>Simple text</p>"
    processed_html, processed_markdown = (
        preprocessor_with_confluence.process_html_content(
            html, confluence_client=MockConfluenceClient()
        )
    )

    assert processed_html == "<p>Simple text</p>"
    assert processed_markdown.strip() == "Simple text"


def test_process_html_content_preserves_confluence_date_lozenge(
    preprocessor_with_confluence,
):
    """Date lozenges retain values stored only in datetime attributes."""
    html = '<p>Meeting date: <time datetime="2026-02-04" /></p>'

    processed_html, processed_markdown = (
        preprocessor_with_confluence.process_html_content(html)
    )

    assert '<time datetime="2026-02-04">2026-02-04</time>' in processed_html
    assert processed_markdown.strip() == "Meeting date: 2026-02-04"


def test_process_html_content_with_user_mentions(preprocessor_with_confluence):
    """Test HTML content processing with user mentions."""
    html = """
    <ac:link>
        <ri:user ri:account-id="123456"/>
    </ac:link>
    <p>Some text</p>
    """
    processed_html, processed_markdown = (
        preprocessor_with_confluence.process_html_content(
            html, confluence_client=MockConfluenceClient()
        )
    )

    assert "@Test User 123456" in processed_html
    assert "@Test User 123456" in processed_markdown


def test_clean_jira_text_empty(preprocessor_with_jira):
    """Test cleaning empty Jira text."""
    assert preprocessor_with_jira.clean_jira_text("") == ""
    assert preprocessor_with_jira.clean_jira_text(None) == ""


def test_clean_jira_text_user_mentions(preprocessor_with_jira):
    """Test cleaning Jira text with user mentions."""
    text = "Hello [~accountid:123456]!"
    cleaned = preprocessor_with_jira.clean_jira_text(text)
    assert cleaned == "Hello User:123456!"


def test_clean_jira_text_smart_links(preprocessor_with_jira):
    """Test cleaning Jira text with smart links."""
    base_url = "https://example.atlassian.net"

    # Test Jira issue link
    text = f"[Issue|{base_url}/browse/PROJ-123|smart-link]"
    cleaned = preprocessor_with_jira.clean_jira_text(text)
    assert cleaned == f"[PROJ-123]({base_url}/browse/PROJ-123)"

    # Test Confluence page link from mock data
    confluence_url = (
        f"{base_url}/wiki/spaces/PROJ/pages/987654321/Example+Meeting+Notes"
    )
    processed_url = f"{base_url}/wiki/spaces/PROJ/pages/987654321/ExampleMeetingNotes"
    text = f"[Meeting Notes|{confluence_url}|smart-link]"
    cleaned = preprocessor_with_jira.clean_jira_text(text)
    assert cleaned == f"[Example Meeting Notes]({processed_url})"


@pytest.mark.parametrize(
    ("issue_key", "expected"),
    [
        (
            "B7-214-68901",
            "[B7-214-68901](https://example.atlassian.net/browse/B7-214-68901)",
        ),
        (
            "B7-214--68901",
            "[Issue](https://example.atlassian.net/browse/B7-214--68901)",
        ),
        (
            "B7-214-",
            "[Issue](https://example.atlassian.net/browse/B7-214-)",
        ),
        (
            "B7-214-68901A",
            "[Issue](https://example.atlassian.net/browse/B7-214-68901A)",
        ),
    ],
)
def test_clean_jira_text_smart_links_validate_hyphenated_issue_keys(
    preprocessor_with_jira, issue_key, expected
):
    """Smart links preserve valid keys and reject malformed suffix segments."""
    base_url = "https://example.atlassian.net"
    text = f"[Issue|{base_url}/browse/{issue_key}|smart-link]"

    assert preprocessor_with_jira.clean_jira_text(text) == expected


def test_clean_jira_text_smart_links_strip_complete_hyphenated_issue_key(
    preprocessor_with_jira,
):
    """Confluence smart-link titles strip the complete issue key."""
    base_url = "https://example.atlassian.net"
    confluence_url = (
        f"{base_url}/wiki/spaces/PROJ/pages/987654321/"
        "B7-214-68901+Example+Meeting+Notes"
    )
    text = f"[Meeting Notes|{confluence_url}|smart-link]"

    assert preprocessor_with_jira._process_smart_links(text) == (
        f"[Example Meeting Notes]({confluence_url})"
    )


def test_clean_jira_text_html_content(preprocessor_with_jira):
    """Test cleaning Jira text with HTML content."""
    text = "<p>This is <b>bold</b> text</p>"
    cleaned = preprocessor_with_jira.clean_jira_text(text)
    assert cleaned.strip() == "This is **bold** text"


def test_clean_jira_text_combined(preprocessor_with_jira):
    """Test cleaning Jira text with multiple elements."""
    base_url = "https://example.atlassian.net"
    text = f"""
    <p>Hello [~accountid:123456]!</p>
    <p>Check out [PROJ-123|{base_url}/browse/PROJ-123|smart-link]</p>
    """
    cleaned = preprocessor_with_jira.clean_jira_text(text)
    assert "Hello User:123456!" in cleaned
    assert f"[PROJ-123]({base_url}/browse/PROJ-123)" in cleaned


def test_process_html_content_error_handling(preprocessor_with_confluence):
    """Test error handling in process_html_content."""
    with pytest.raises(Exception):
        preprocessor_with_confluence.process_html_content(
            None, confluence_client=MockConfluenceClient()
        )


def test_clean_jira_text_with_invalid_html(preprocessor_with_jira):
    """Test cleaning Jira text with invalid HTML."""
    text = "<p>Unclosed paragraph with <b>bold</b"
    cleaned = preprocessor_with_jira.clean_jira_text(text)
    assert "Unclosed paragraph with **bold**" in cleaned


def test_process_mentions_error_handling(preprocessor_with_jira):
    """Test error handling in _process_mentions."""
    text = "[~accountid:invalid]"
    processed = preprocessor_with_jira._process_mentions(text, r"\[~accountid:(.*?)\]")
    assert "User:invalid" in processed


def test_jira_to_markdown(preprocessor_with_jira):
    """Test conversion of Jira markup to Markdown."""
    # Test headers
    assert preprocessor_with_jira.jira_to_markdown("h1. Heading 1") == "# Heading 1"
    assert preprocessor_with_jira.jira_to_markdown("h2. Heading 2") == "## Heading 2"

    # Test text formatting
    assert preprocessor_with_jira.jira_to_markdown("*bold text*") == "**bold text**"
    assert preprocessor_with_jira.jira_to_markdown("_italic text_") == "*italic text*"

    # Test escaped delimiters are preserved, not paired as emphasis (issue #1610)
    assert (
        preprocessor_with_jira.jira_to_markdown(r"QUALITY\_GATES\_LLM\_ENABLED")
        == r"QUALITY\_GATES\_LLM\_ENABLED"
    )
    assert preprocessor_with_jira.jira_to_markdown(r"foo\_bar") == r"foo\_bar"
    assert (
        preprocessor_with_jira.jira_to_markdown(r"my\_var\_x and her\_var")
        == r"my\_var\_x and her\_var"
    )
    assert "*" not in preprocessor_with_jira.jira_to_markdown(
        r"my\_var\_x and her\_var"
    )
    assert (
        preprocessor_with_jira.jira_to_markdown(r"escaped \*stars\* stay literal")
        == r"escaped \*stars\* stay literal"
    )

    # Test code blocks
    assert preprocessor_with_jira.jira_to_markdown("{{code}}") == "`code`"

    # For multiline code blocks, check content is preserved rather than exact format
    converted_code_block = preprocessor_with_jira.jira_to_markdown(
        "{code}\nmultiline code\n{code}"
    )
    assert "```" in converted_code_block
    assert "multiline code" in converted_code_block

    # Test lists
    assert preprocessor_with_jira.jira_to_markdown("* Item 1") == "- Item 1"
    assert preprocessor_with_jira.jira_to_markdown("# Item 1") == "1. Item 1"

    # Test complex Jira markup
    complex_jira = """
h1. Project Overview

h2. Introduction
This project aims to *improve* the user experience.

h3. Features
* Feature 1
* Feature 2

h3. Code Example
{code:python}
def hello():
    print("Hello World")
{code}

For more information, see [our website|https://example.com].
"""

    converted = preprocessor_with_jira.jira_to_markdown(complex_jira)
    assert "# Project Overview" in converted
    assert "## Introduction" in converted
    assert "**improve**" in converted
    assert "- Feature 1" in converted
    assert "```python" in converted
    assert "[our website](https://example.com)" in converted


@pytest.mark.parametrize(
    ("wiki", "expected"),
    [
        ("* Item with *bold text*.", "- Item with **bold text**."),
        ("* Item with *two* bold *spans*.", "- Item with **two** bold **spans**."),
        ("* Item with a lone * asterisk.", "- Item with a lone * asterisk."),
        ("** Level two.", "  - Level two."),
        ("*** Level three.", "    - Level three."),
        ("** Nested *bold* and _italic_.", "  - Nested **bold** and *italic*."),
        ("*# Ordered *child*.", "  1. Ordered **child**."),
        ("#* Unordered *child*.", "  - Unordered **child**."),
    ],
)
def test_jira_to_markdown_list_markers_are_not_emphasis(
    preprocessor_with_jira, wiki, expected
):
    """Preserve list depth and format emphasis within the item body (#1651)."""
    assert preprocessor_with_jira.jira_to_markdown(wiki) == expected


@pytest.mark.parametrize(
    ("wiki", "expected"),
    [
        ("0 * * * *", "0 * * * *"),
        ("*.py and *.ts", "*.py and *.ts"),
        ("a _ b _ c", "a _ b _ c"),
        ("5 * * * * runs *now* or _later_", "5 * * * * runs **now** or *later*"),
        ("*open\nclose*", "*open\nclose*"),
        ("src/**/*.py", "src/**/*.py"),
        ("2 ** 3 ** 4", "2 ** 3 ** 4"),
        ("Password: ****", "Password: ****"),
        ("Name: ______ Date: ______", "Name: ______ Date: ______"),
        ("src/**/*.py is *bold*", "src/**/*.py is **bold**"),
        ("*.log, build/**", "*.log, build/**"),
        ("*.py and src/**/foo.ts", "*.py and src/**/foo.ts"),
        ("*.md in docs/**/ is *bold*", "*.md in docs/**/ is **bold**"),
    ],
)
def test_jira_to_markdown_keeps_literal_delimiters(
    preprocessor_with_jira, wiki, expected
):
    """Repeated delimiters and ones with inner whitespace are literal text."""
    assert preprocessor_with_jira.jira_to_markdown(wiki) == expected


def test_jira_to_markdown_citation(preprocessor_with_jira):
    """Test citation markup conversion and that unmatched ?? does not cause ReDoS."""
    # Matched citation
    assert "<cite>cited text</cite>" in preprocessor_with_jira.jira_to_markdown(
        "??cited text??"
    )

    # Citation with a single ? inside
    result = preprocessor_with_jira.jira_to_markdown("??is this cited? yes??")
    assert "<cite>" in result

    # Unmatched ?? followed by inline code must complete quickly (was ReDoS before fix)
    text = "* (??) Some weird formatting"
    result = preprocessor_with_jira.jira_to_markdown(text)
    assert "<cite>" not in result


def test_jira_to_markdown_citation_no_redos(preprocessor_with_jira):
    """Regression test: complex Jira wiki markup with unmatched ?? must not hang."""
    description = (
        "h2. Known limitations\n"
        "* (??) The {{retry-handler}} -> {{fallback}} path is *broken* "
        "if the upstream timeout during {{retry-handler}} has not "
        "elapsed yet. Each component would need to track pending "
        "requests and report a metric. _This means a request could "
        "be stuck in {{retry-handler}} indefinitely._\n"
        "* Each component must validate the configuration and *stop* "
        "after detecting an invalid setting.\n"
        "h2. Monitoring\n"
        "* Report the current status through a *metric*."
    )
    result = preprocessor_with_jira.jira_to_markdown(description)
    assert "Known limitations" in result
    assert "retry-handler" in result


def test_markdown_to_jira(preprocessor_with_jira):
    """Test conversion of Markdown to Jira markup."""
    # Test headers
    assert preprocessor_with_jira.markdown_to_jira("# Heading 1") == "h1. Heading 1"
    assert preprocessor_with_jira.markdown_to_jira("## Heading 2") == "h2. Heading 2"

    # Test text formatting
    assert preprocessor_with_jira.markdown_to_jira("**bold text**") == "*bold text*"
    assert preprocessor_with_jira.markdown_to_jira("*italic text*") == "_italic text_"

    # Test code blocks
    assert preprocessor_with_jira.markdown_to_jira("`code`") == "{{code}}"

    # For multiline code blocks, check content is preserved rather than exact format
    converted_code_block = preprocessor_with_jira.markdown_to_jira(
        "```\nmultiline code\n```"
    )
    assert "{code}" in converted_code_block
    assert "multiline code" in converted_code_block

    # Test lists
    list_conversion = preprocessor_with_jira.markdown_to_jira("- Item 1")
    assert "* Item 1" in list_conversion

    numbered_list = preprocessor_with_jira.markdown_to_jira("1. Item 1")
    assert "Item 1" in numbered_list
    assert "1" in numbered_list

    # Test complex Markdown
    complex_markdown = """
# Project Overview

## Introduction
This project aims to **improve** the user experience.

### Features
- Feature 1
- Feature 2

### Code Example
```python
def hello():
    print("Hello World")
```

For more information, see [our website](https://example.com).
"""

    converted = preprocessor_with_jira.markdown_to_jira(complex_markdown)
    assert "h1. Project Overview" in converted
    assert "h2. Introduction" in converted
    assert "*improve*" in converted
    assert "* Feature 1" in converted
    assert "{code:python}" in converted
    assert "[our website|https://example.com]" in converted


def test_markdown_nested_bullet_list_2space(preprocessor_with_jira):
    """Test that 2-space indented bullet lists convert correctly to Jira format."""
    markdown = "* Item A\n  * Sub-item A.1\n    * Sub-sub A.1.1\n* Item B"
    expected = "* Item A\n** Sub-item A.1\n*** Sub-sub A.1.1\n* Item B"
    result = preprocessor_with_jira.markdown_to_jira(markdown)
    assert result == expected


def test_markdown_nested_numbered_list_2space(preprocessor_with_jira):
    """Test that 2-space indented numbered lists convert correctly to Jira format."""
    markdown = "1. Item A\n  1. Sub-item A.1\n    1. Sub-sub A.1.1\n2. Item B"
    expected = "# Item A\n## Sub-item A.1\n### Sub-sub A.1.1\n# Item B"
    result = preprocessor_with_jira.markdown_to_jira(markdown)
    assert result == expected


def test_jira_markup_translation_disabled(
    preprocessor_with_jira_markup_translation_disabled,
):
    """Test that markup translation is disabled and original text is preserved."""
    mixed_markup = "h1. Jira Heading with **markdown bold** and {{jira code}} and *markdown italic*"

    # Both methods should return the original text unchanged
    assert (
        preprocessor_with_jira_markup_translation_disabled.markdown_to_jira(
            mixed_markup
        )
        == mixed_markup
    )
    assert (
        preprocessor_with_jira_markup_translation_disabled.jira_to_markdown(
            mixed_markup
        )
        == mixed_markup
    )

    # clean_jira_text should also preserve markup (only process mentions/links)
    result = preprocessor_with_jira_markup_translation_disabled.clean_jira_text(
        mixed_markup
    )
    assert "h1. Jira Heading" in result
    assert "**markdown bold**" in result
    assert "{{jira code}}" in result


def test_markdown_to_confluence_storage(preprocessor_with_confluence):
    """Test conversion of Markdown to Confluence storage format."""
    markdown = """# Heading 1

This is some **bold** and *italic* text.

- List item 1
- List item 2

[Link text](https://example.com)
"""

    # Convert markdown to storage format
    storage_format = preprocessor_with_confluence.markdown_to_confluence_storage(
        markdown
    )

    # Verify basic structure (we don't need to test the exact conversion, as that's handled by md2conf)
    assert "<h1>" in storage_format
    assert "Heading 1" in storage_format
    assert "<strong>" in storage_format or "<b>" in storage_format  # Bold
    assert "<em>" in storage_format or "<i>" in storage_format  # Italic
    assert "<a href=" in storage_format.lower()  # Link
    assert "example.com" in storage_format


def test_process_confluence_profile_macro(preprocessor_with_confluence):
    """Test processing Confluence User Profile Macro in page content."""
    html_content = MOCK_PAGE_RESPONSE["body"]["storage"]["value"]
    processed_html, processed_markdown = (
        preprocessor_with_confluence.process_html_content(
            html_content, confluence_client=MockConfluenceClient()
        )
    )
    # Should replace macro with @Test User user123
    assert "@Test User user123" in processed_html
    assert "@Test User user123" in processed_markdown


def test_process_confluence_profile_macro_malformed(preprocessor_with_confluence):
    """Test processing malformed User Profile Macro (missing user param and ri:user)."""
    # Macro missing ac:parameter
    html_missing_param = '<ac:structured-macro ac:name="profile"></ac:structured-macro>'
    processed_html, processed_markdown = (
        preprocessor_with_confluence.process_html_content(
            html_missing_param, confluence_client=MockConfluenceClient()
        )
    )
    assert "[User Profile Macro (Malformed)]" in processed_html
    assert "[User Profile Macro (Malformed)]" in processed_markdown

    # Macro with ac:parameter but missing ri:user
    html_missing_riuser = '<ac:structured-macro ac:name="profile"><ac:parameter ac:name="user"></ac:parameter></ac:structured-macro>'
    processed_html, processed_markdown = (
        preprocessor_with_confluence.process_html_content(
            html_missing_riuser, confluence_client=MockConfluenceClient()
        )
    )
    assert "[User Profile Macro (Malformed)]" in processed_html
    assert "[User Profile Macro (Malformed)]" in processed_markdown


def test_process_confluence_profile_macro_fallback():
    """Test fallback when confluence_client is None."""
    from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor

    html = (
        '<ac:structured-macro ac:name="profile">'
        '<ac:parameter ac:name="user">'
        '<ri:user ri:account-id="user999" />'
        "</ac:parameter>"
        "</ac:structured-macro>"
    )
    preprocessor = ConfluencePreprocessor(base_url="https://example.atlassian.net")
    processed_html, processed_markdown = preprocessor.process_html_content(
        html, confluence_client=None
    )
    assert "[User Profile: user999]" in processed_html
    assert "[User Profile: user999]" in processed_markdown


def test_process_user_profile_macro_multiple():
    """Test processing multiple User Profile Macros with account-id, userkey, and username."""
    from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor

    html = (
        "<p>This page mentions a user via profile macro: "
        '<ac:structured-macro ac:name="profile" ac:schema-version="1">'
        '<ac:parameter ac:name="user">'
        '<ri:user ri:account-id="test-account-id-123" />'
        "</ac:parameter>"
        "</ac:structured-macro>. "
        "And another one: "
        '<ac:structured-macro ac:name="profile" ac:schema-version="1">'
        '<ac:parameter ac:name="user">'
        '<ri:user ri:userkey="test-userkey-456" />'
        "</ac:parameter>"
        "</ac:structured-macro>. "
        "And a third: "
        '<ac:structured-macro ac:name="profile" ac:schema-version="1">'
        '<ac:parameter ac:name="user">'
        '<ri:user ri:username="test-username-789" />'
        "</ac:parameter>"
        "</ac:structured-macro>."
        "</p>"
    )

    class CustomMockConfluenceClient:
        def get_user_details_by_accountid(self, account_id):
            return (
                {"displayName": "Test User One"}
                if account_id == "test-account-id-123"
                else {}
            )

        def get_user_details_by_userkey(self, userkey):
            return (
                {"displayName": "Test User Two"}
                if userkey == "test-userkey-456"
                else {}
            )

        def get_user_details_by_username(self, username):
            return (
                {"displayName": "Test User Three"}
                if username == "test-username-789"
                else {}
            )

    preprocessor = ConfluencePreprocessor(base_url="https://example.atlassian.net")
    processed_html, processed_markdown = preprocessor.process_html_content(
        html, confluence_client=CustomMockConfluenceClient()
    )
    assert "@Test User One" in processed_html
    assert "@Test User Two" in processed_html
    assert "@Test User Three" in processed_html
    assert "@Test User One" in processed_markdown
    assert "@Test User Two" in processed_markdown
    assert "@Test User Three" in processed_markdown


def test_markdown_to_confluence_no_automatic_anchors():
    """Test that heading_anchors=False prevents automatic anchor generation (regression for issue #488)."""
    from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor

    markdown_with_headings = """
# Main Title
Some content here.

## Subsection
More content.

### Deep Section
Final content.
"""

    preprocessor = ConfluencePreprocessor(base_url="https://example.atlassian.net")
    result = preprocessor.markdown_to_confluence_storage(markdown_with_headings)

    # Should not contain automatically generated anchor IDs
    assert 'id="main-title"' not in result.lower()
    assert 'id="subsection"' not in result.lower()
    assert 'id="deep-section"' not in result.lower()

    # Should still contain proper heading tags
    assert "<h1>Main Title</h1>" in result
    assert "<h2>Subsection</h2>" in result
    assert "<h3>Deep Section</h3>" in result


def test_markdown_to_confluence_style_preservation():
    """Test that styled content is preserved during conversion."""
    from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor

    markdown_with_styles = """
# Title with **bold** text

This paragraph has *italic* and **bold** text.

```python
def hello():
    return "world"
```

- Item with **bold**
- Item with *italic*

> Blockquote with **formatting**

[Link text](https://example.com) with description.
"""

    preprocessor = ConfluencePreprocessor(base_url="https://example.atlassian.net")
    result = preprocessor.markdown_to_confluence_storage(markdown_with_styles)

    # Check that formatting is preserved
    assert "<strong>bold</strong>" in result
    assert "<em>italic</em>" in result
    assert "<blockquote>" in result
    assert '<a href="https://example.com">Link text</a>' in result
    assert "ac:structured-macro" in result  # Code block macro
    assert 'ac:name="code"' in result
    assert '<ac:parameter ac:name="language">py</ac:parameter>' in result


def test_markdown_to_confluence_optional_anchor_generation():
    """Test that enable_heading_anchors parameter controls anchor generation."""
    from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor

    markdown_with_headings = """
# Main Title
Content here.

## Subsection
More content.
"""

    preprocessor = ConfluencePreprocessor(base_url="https://example.atlassian.net")

    # Test with anchors disabled (default)
    result_no_anchors = preprocessor.markdown_to_confluence_storage(
        markdown_with_headings
    )
    assert 'id="main-title"' not in result_no_anchors.lower()
    assert 'id="subsection"' not in result_no_anchors.lower()

    # Test with anchors enabled
    result_with_anchors = preprocessor.markdown_to_confluence_storage(
        markdown_with_headings, enable_heading_anchors=True
    )
    # When anchors are enabled, they should be present
    # Note: md2conf may use different anchor formats, so we check for presence of id attributes
    assert "<h1>" in result_with_anchors
    assert "<h2>" in result_with_anchors


# Regression tests: bare-filename images produce "Preview unavailable"


class TestFixAttachmentImages:
    """Unit tests for ConfluencePreprocessor._fix_attachment_images."""

    def setup_method(self):
        from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor

        self.fix = ConfluencePreprocessor._fix_attachment_images

    def test_bare_filename_replaced_with_attachment_macro(self):
        html = '<img src="chart.png" alt="Revenue chart"/>'
        result = self.fix(html)
        assert 'ac:alt="Revenue chart"' in result
        assert 'ri:filename="chart.png"' in result
        assert "<img" not in result

    def test_alt_text_preserved(self):
        html = '<img alt="My diagram" src="diagram.svg"/>'
        result = self.fix(html)
        assert 'ac:alt="My diagram"' in result
        assert 'ri:filename="diagram.svg"' in result

    def test_missing_alt_defaults_to_empty_string(self):
        html = '<img src="figure.png"/>'
        result = self.fix(html)
        assert 'ac:alt=""' in result
        assert 'ri:filename="figure.png"' in result

    def test_https_url_left_untouched(self):
        html = '<img src="https://example.com/logo.png" alt="logo"/>'
        assert self.fix(html) == html

    def test_http_url_left_untouched(self):
        html = '<img src="http://example.com/img.jpg" alt="x"/>'
        assert self.fix(html) == html

    def test_data_uri_left_untouched(self):
        html = '<img src="data:image/png;base64,abc123" alt="inline"/>'
        assert self.fix(html) == html

    def test_absolute_path_left_untouched(self):
        html = '<img src="/images/logo.png" alt="logo"/>'
        assert self.fix(html) == html

    def test_protocol_relative_url_left_untouched(self):
        html = '<img src="//cdn.example.com/logo.png" alt="logo"/>'
        assert self.fix(html) == html

    def test_anchor_reference_left_untouched(self):
        html = '<img src="#inline-image" alt="logo"/>'
        assert self.fix(html) == html

    def test_relative_path_uses_md2conf_attachment_name(self):
        html = '<img src="images/chart 1.png" alt="Chart"/>'
        result = self.fix(html)
        assert 'ri:filename="images_chart_1.png"' in result

    def test_xml_sensitive_values_are_escaped(self):
        html = '<img src="chart & q.png" alt="A & B"/>'
        result = self.fix(html)
        assert 'ac:alt="A &amp; B"' in result
        assert 'ri:filename="chart___q.png"' in result

    def test_dimensions_are_preserved(self):
        html = '<img src="chart.png" alt="Chart" width="600" height="400"/>'
        result = self.fix(html)
        assert 'ac:width="600"' in result
        assert 'ac:height="400"' in result

    def test_mixed_content_only_bare_filenames_rewritten(self):
        html = (
            '<img src="local.png" alt="local"/>'
            '<img src="https://cdn.example.com/remote.png" alt="remote"/>'
        )
        result = self.fix(html)
        assert "ri:filename" in result
        assert "https://cdn.example.com/remote.png" in result
        assert '<img src="local.png"' not in result

    def test_no_img_tags_unchanged(self):
        html = "<p>No images here</p>"
        assert self.fix(html) == html


def test_markdown_to_confluence_storage_attachment_image():
    """Regression: bare-filename images must produce ac:image attachment macros."""
    from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor

    preprocessor = ConfluencePreprocessor(base_url="https://example.atlassian.net")
    result = preprocessor.markdown_to_confluence_storage("![Revenue chart](chart.png)")
    assert "ri:filename" in result, (
        "Expected Confluence attachment macro, got: " + result
    )
    assert 'ri:filename="chart.png"' in result
    assert "<img" not in result, (
        "Raw <img> tag found - will show as 'Preview unavailable'"
    )


def test_markdown_to_confluence_storage_external_image_unchanged():
    """External image URLs must not be rewritten to attachment macros."""
    from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor

    preprocessor = ConfluencePreprocessor(base_url="https://example.atlassian.net")
    result = preprocessor.markdown_to_confluence_storage(
        "![Logo](https://example.com/logo.png)"
    )
    assert "https://example.com/logo.png" in result
    assert 'ri:filename="https://example.com/logo.png"' not in result


# Issue #786 regression tests - Wiki Markup Corruption


def test_markdown_to_jira_header_requires_space(preprocessor_with_jira):
    """Test that # requires space to be converted to heading (issue #786)."""
    # With space - Markdown heading, should convert
    assert preprocessor_with_jira.markdown_to_jira("# Heading") == "h1. Heading"
    assert preprocessor_with_jira.markdown_to_jira("## Subheading") == "h2. Subheading"
    assert preprocessor_with_jira.markdown_to_jira("### Level 3") == "h3. Level 3"

    # Without space - could be Jira numbered list, should NOT convert
    assert preprocessor_with_jira.markdown_to_jira("#item") == "#item"
    assert preprocessor_with_jira.markdown_to_jira("##nested") == "##nested"
    assert preprocessor_with_jira.markdown_to_jira("###deep") == "###deep"


def test_markdown_to_jira_preserves_jira_list_syntax(preprocessor_with_jira):
    """Test that Jira list syntax (asterisks + space) is preserved (issue #786)."""
    # Jira nested bullets - should NOT be converted to bold
    jira_list = "* First level\n** Second level\n*** Third level"
    result = preprocessor_with_jira.markdown_to_jira(jira_list)
    assert "** Second level" in result  # Preserved, not converted
    assert "*** Third level" in result  # Preserved, not converted

    # Single Jira bullet should also be preserved
    assert preprocessor_with_jira.markdown_to_jira("* Item") == "* Item"


def test_markdown_to_jira_inline_bold_still_converts(preprocessor_with_jira):
    """Test that inline Markdown bold/italic still converts (issue #786)."""
    # Inline bold should still work
    assert (
        preprocessor_with_jira.markdown_to_jira("text **bold** text")
        == "text *bold* text"
    )
    assert (
        preprocessor_with_jira.markdown_to_jira("text *italic* text")
        == "text _italic_ text"
    )


def test_markdown_to_jira_bold_without_space_still_converts(preprocessor_with_jira):
    """Test that Markdown bold (no space after **) still converts (issue #786)."""
    # These should still be converted (existing behavior preserved)
    assert preprocessor_with_jira.markdown_to_jira("**bold text**") == "*bold text*"
    assert preprocessor_with_jira.markdown_to_jira("*italic text*") == "_italic text_"


@pytest.mark.parametrize(
    "text",
    [
        "0 * * * *",
        "*.py and *.ts",
        "2 * 3 * 4",
        "2 ** 3 ** 4",
        "2**8 = 256",
        "src/**/*.py",
        "a _ b _ c",
        "Name: ______ Date: ______",
        "Password: ****",
    ],
)
def test_markdown_to_jira_keeps_literal_delimiters(preprocessor_with_jira, text):
    """Delimiters that cannot open and close emphasis are literal text."""
    assert preprocessor_with_jira.markdown_to_jira(text) == text


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        ("5 * * * * runs **now**", "5 * * * * runs *now*"),
        ("*a* and 2 * 3 * 4 and __b__", "_a_ and 2 * 3 * 4 and *b*"),
        ("- a\n  * b with *em*", "* a\n** b with _em_"),
        ("*a **b** c*", "_a **b** c_"),
        ("|cron|\n|---|\n|0 * * * *|", "||cron||\n|0 * * * *|"),
        ("foo*bar*baz (*x*) **`c`**", "foo_bar_baz (_x_) *{{c}}*"),
        ("*.py files are **important**", "*.py files are *important*"),
        ("*.py files are *important*", "*.py files are _important_"),
        ("*.py files are ***important***", "*.py files are *important*"),
        ("src/**/*.py is **important**", "src/**/*.py is *important*"),
        ("*a **b*** and *c*", "_a **b**_ and _c_"),
    ],
)
def test_markdown_to_jira_emphasis_next_to_literal_delimiters(
    preprocessor_with_jira, markdown, expected
):
    """Literal delimiters do not stop real emphasis from converting."""
    assert preprocessor_with_jira.markdown_to_jira(markdown) == expected


def test_markdown_to_jira_preserves_intraword_underscores(preprocessor_with_jira):
    """Intraword underscores are literal per CommonMark, not emphasis.

    The Jira wiki renderer italicizes ``_word_``, so identifiers containing
    underscores (snake_case, customfield IDs, etc.) must be emitted with the
    underscores escaped (``\\_``) — otherwise ``foo_bar_baz`` renders with a
    spurious italic span around ``bar``.
    """
    # Single intraword underscore.
    assert (
        preprocessor_with_jira.markdown_to_jira("the foo_bar identifier")
        == "the foo\\_bar identifier"
    )
    # Multiple intraword underscores in one token.
    assert (
        preprocessor_with_jira.markdown_to_jira("baseline_samples_5m paused")
        == "baseline\\_samples\\_5m paused"
    )
    # Custom field IDs are a common real-world case.
    assert (
        preprocessor_with_jira.markdown_to_jira("set customfield_10101 to 5")
        == "set customfield\\_10101 to 5"
    )
    # Two identifiers on one line must not pair into a cross-token italic span.
    assert (
        preprocessor_with_jira.markdown_to_jira("netflow_ap and sre_analytics")
        == "netflow\\_ap and sre\\_analytics"
    )
    # Double underscore runs inside identifiers are also literal in CommonMark.
    assert (
        preprocessor_with_jira.markdown_to_jira("the foo__bar__baz identifier")
        == "the foo\\_\\_bar\\_\\_baz identifier"
    )
    # Jira list lines still need escaping inside the item text.
    assert (
        preprocessor_with_jira.markdown_to_jira("* customfield_10101 item")
        == "* customfield\\_10101 item"
    )


def test_markdown_to_jira_word_boundary_underscore_still_italicizes(
    preprocessor_with_jira,
):
    """Genuine ``_emphasis_`` at word boundaries must still convert to italic."""
    assert (
        preprocessor_with_jira.markdown_to_jira("an _italic phrase_ here")
        == "an _italic phrase_ here"
    )
    assert preprocessor_with_jira.markdown_to_jira("_italic text_") == "_italic text_"
    assert preprocessor_with_jira.markdown_to_jira("__bold text__") == "*bold text*"


def test_literal_braces_in_mixed_markdown(
    preprocessor_with_jira: JiraPreprocessor,
) -> None:
    """Quote the same braces according to each context in a single write."""
    assert preprocessor_with_jira.markdown_to_jira(
        'Send {"ok": 1} or `{x: {}}` to [{user}](https://host/{user})'
    ) == (
        r'Send \{"ok": 1\} or {{&#123;x: &#123;&#125;&#125;}}'
        r" to [\{user\}|https://host/{user}]"
    )


def test_markdown_to_jira_underscore_in_inline_code_untouched(preprocessor_with_jira):
    """Underscores inside inline code spans stay inside monospace, unescaped."""
    assert (
        preprocessor_with_jira.markdown_to_jira("call `find_provider_by_url` now")
        == "call {{find_provider_by_url}} now"
    )


def test_markdown_to_jira_preserves_underscores_in_url_targets(
    preprocessor_with_jira,
):
    """URL targets keep literal underscores while visible text is escaped."""
    assert (
        preprocessor_with_jira.markdown_to_jira(
            "[runbook](https://example.com/foo_bar)"
        )
        == "[runbook|https://example.com/foo_bar]"
    )
    assert (
        preprocessor_with_jira.markdown_to_jira(
            "[foo_bar](https://example.com/foo_bar)"
        )
        == "[foo\\_bar|https://example.com/foo_bar]"
    )
    assert (
        preprocessor_with_jira.markdown_to_jira(
            "![diagram](https://example.com/foo_bar.png)"
        )
        == "!https://example.com/foo_bar.png|alt=diagram!"
    )
    assert (
        preprocessor_with_jira.markdown_to_jira("![](https://example.com/foo_bar.png)")
        == "!https://example.com/foo_bar.png!"
    )
    assert (
        preprocessor_with_jira.markdown_to_jira("<https://example.com/foo_bar>")
        == "[https://example.com/foo_bar]"
    )


def test_markdown_to_jira_escapes_bare_curly_braces(preprocessor_with_jira):
    """Bare curly braces in plain text are escaped so Jira does not parse macros."""
    convert = preprocessor_with_jira.markdown_to_jira
    assert (
        convert('Filter {a: 1} and JSON {"key": "val"} in text')
        == r'Filter \{a: 1\} and JSON \{"key": "val"\} in text'
    )
    assert (
        convert("Use {code} or {color:red} here")
        == r"Use \{code\} or \{color:red\} here"
    )
    assert (
        convert("Empty {} and unpaired { or }") == r"Empty \{\} and unpaired \{ or \}"
    )
    assert convert("open { only") == r"open \{ only"
    assert convert("close } only") == r"close \} only"
    # Odd number of preceding backslashes means the brace is already escaped.
    assert convert(r"Already \{a: 1\}") == r"Already \{a: 1\}"
    assert convert(r"Escaped \\\{a\\\}") == r"Escaped \\\{a\\\}"
    # Even number of preceding backslashes leaves the brace unescaped.
    assert convert(r"Literal \\{a\\}") == r"Literal \\\{a\\\}"
    assert convert("**{a}**") == r"*\{a\}*"
    # Synthetic {color} wrappers stay intact while braces inside the text are escaped.
    assert (
        convert('<span style="color:#ff0000">{x}</span>')
        == r"{color:#ff0000}\{x\}{color}"
    )
    assert (
        convert('<span style="color:#ff0000">red</span>') == "{color:#ff0000}red{color}"
    )
    assert convert("| k |\n|---|\n| {b} |") == "||k||\n|\\{b\\}|"


def test_markdown_to_jira_escapes_braces_in_inline_code(preprocessor_with_jira):
    """Inline code braces use HTML entities so they do not break {{...}} spans."""
    convert = preprocessor_with_jira.markdown_to_jira
    assert (
        convert('Selector `{"id": "default"}`')
        == 'Selector {{&#123;"id": "default"&#125;}}'
    )
    assert (
        convert("Inline `{client_ping: 'client_ping'}`")
        == "Inline {{&#123;client_ping: 'client_ping'&#125;}}"
    )
    assert (
        convert("`{`, `}`, and `{{nested}}`")
        == "{{&#123;}}, {{&#125;}}, and {{&#123;&#123;nested&#125;&#125;}}"
    )
    assert convert("`plain_code`") == "{{plain_code}}"
    assert convert('| k |\n|---|\n| `{"d": 1}` |') == '||k||\n|{{&#123;"d": 1&#125;}}|'
    assert (
        convert("[`{a}`](https://example.com)")
        == "[{{&#123;a&#125;}}|https://example.com]"
    )


def test_markdown_to_jira_preserves_braces_in_code_blocks_urls_and_disabled(
    preprocessor_with_jira,
    preprocessor_with_jira_markup_translation_disabled,
):
    """Fenced code blocks, URL targets, and disabled-translation inputs stay raw."""
    convert = preprocessor_with_jira.markdown_to_jira
    assert convert('```json\n{"a": 1}\n```') == '{code:json}\n{"a": 1}\n{code}'
    assert (
        convert("[api](https://example.com/users/{id})")
        == "[api|https://example.com/users/{id}]"
    )
    assert (
        convert("[{id}](https://example.com/users/{id})")
        == r"[\{id\}|https://example.com/users/{id}]"
    )
    assert (
        convert("<https://example.com/users/{id}>")
        == "[https://example.com/users/{id}]"
    )
    assert (
        convert("![alt {x}](https://example.com/{id}.png)")
        == r"!https://example.com/{id}.png|alt=alt \{x\}!"
    )
    raw = 'Use {code} and `{"a": 1}`'
    assert (
        preprocessor_with_jira_markup_translation_disabled.markdown_to_jira(raw) == raw
    )


# Issue #893 regression tests - Code Block Content Corruption


def test_markdown_to_jira_code_block_preserves_hash(preprocessor_with_jira):
    """Test that # characters inside code blocks are preserved (issue #893)."""
    markdown = """Here's a script:

```
#!/bin/bash

# This is a comment
echo "hello"
```"""
    result = preprocessor_with_jira.markdown_to_jira(markdown)

    # The shebang and comment should be preserved, not converted to headings
    assert "#!/bin/bash" in result
    assert "# This is a comment" in result
    assert "h1." not in result  # Should NOT have heading conversion


def test_markdown_to_jira_code_block_with_language_preserves_hash(
    preprocessor_with_jira,
):
    """Test that # in code blocks with language specifier is preserved (issue #893)."""
    markdown = """```python
# Python comment
def hello():
    print("world")
```"""
    result = preprocessor_with_jira.markdown_to_jira(markdown)

    assert "# Python comment" in result
    assert "h1." not in result


def test_markdown_to_jira_code_block_multiple_hash_lines(preprocessor_with_jira):
    """Test multiple # lines in code block are all preserved (issue #893)."""
    markdown = """```bash
# First comment
# Second comment
# Third comment
echo "test"
```"""
    result = preprocessor_with_jira.markdown_to_jira(markdown)

    assert "# First comment" in result
    assert "# Second comment" in result
    assert "# Third comment" in result
    assert result.count("h1.") == 0


def test_markdown_to_jira_inline_code_preserves_hash(preprocessor_with_jira):
    """Test that # in inline code is preserved (issue #893)."""
    markdown = "The shebang line is `#!/bin/bash` in shell scripts."
    result = preprocessor_with_jira.markdown_to_jira(markdown)

    assert "#!/bin/bash" in result
    assert "h1." not in result


def test_markdown_to_jira_mixed_code_and_headers(preprocessor_with_jira):
    """Test that headers outside code blocks still convert while code is preserved."""
    markdown = """# Real Heading

Here's some code:

```
# This is a comment, not a heading
```

## Another Heading"""
    result = preprocessor_with_jira.markdown_to_jira(markdown)

    # Headers should convert
    assert "h1. Real Heading" in result
    assert "h2. Another Heading" in result

    # Code block content should be preserved
    assert "# This is a comment" in result


# Issue #904 regression tests - Jira ordered list items converted to headings


def test_jira_ordered_list_not_converted_to_heading(preprocessor_with_jira):
    """Jira wiki ordered list items (# item) must not become h1. headings.

    When input already contains Jira wiki markup (h1.-h6. headings), the
    converter must recognise it as Jira wiki format and leave '# item' alone
    instead of converting it to 'h1. item'.
    """
    jira_wiki = "h3. Next Steps\n\n# Wait for mirrors\n# Apply patch\n# Retry build"
    result = preprocessor_with_jira.markdown_to_jira(jira_wiki)

    assert "# Wait for mirrors" in result
    assert "# Apply patch" in result
    assert "# Retry build" in result
    assert "h3. Next Steps" in result
    assert "h1." not in result
    assert "h2." not in result


def test_jira_nested_ordered_list_not_converted_to_heading(preprocessor_with_jira):
    """Nested Jira ordered list items (## sub) must not become h2. headings."""
    jira_wiki = "h2. Steps\n\n# Step one\n## Sub-step A\n## Sub-step B\n# Step two"
    result = preprocessor_with_jira.markdown_to_jira(jira_wiki)

    assert "# Step one" in result
    assert "## Sub-step A" in result
    assert "## Sub-step B" in result
    assert "# Step two" in result
    assert "h1." not in result
    # only the original h2. heading should remain
    assert result.count("h2.") == 1


def test_jira_ordered_list_only_no_heading_marker(preprocessor_with_jira):
    """Pure Jira ordered list without any heading marker is ambiguous - the
    existing behaviour (treat as Markdown heading) is preserved here because
    there is no reliable signal that the input is Jira wiki format."""
    # This is an explicit documentation of the known limitation:
    # "# Item" alone cannot be distinguished from a Markdown H1 heading.
    result = preprocessor_with_jira.markdown_to_jira("# Item")
    assert result == "h1. Item"


def test_markdown_headings_still_convert_without_jira_markers(preprocessor_with_jira):
    """Pure Markdown headings (no Jira wiki markers present) must still convert."""
    result = preprocessor_with_jira.markdown_to_jira("# Title\n## Section\n### Sub")
    assert result == "h1. Title\nh2. Section\nh3. Sub"


def test_markdown_numbered_list_with_jira_heading_marker(preprocessor_with_jira):
    """Markdown numbered list alongside a Jira heading marker must survive.

    If input mixes Jira wiki headings with Markdown numbered lists (a common
    LLM mistake), the numbered list conversion (1. -> #) must still work and
    the resulting '# item' must NOT be re-converted to 'h1. item'.
    """
    mixed = "h3. Overview\n\n1. First step\n2. Second step"
    result = preprocessor_with_jira.markdown_to_jira(mixed)

    assert "h3. Overview" in result
    assert "# First step" in result
    assert "# Second step" in result
    assert "h1." not in result


def test_markdown_heading_not_suppressed_by_inline_jira_code_at_line_start(
    preprocessor_with_jira,
):
    """{{template}} at line start must NOT suppress Markdown heading conversion.

    '{{variable}}' is valid in Markdown template docs and must not be mistaken
    for a Jira wiki marker.  Heading conversion should still happen.
    """
    md = "{{variable}} should be configured first\n\n# My Heading\n## Sub-section"
    result = preprocessor_with_jira.markdown_to_jira(md)

    assert "h1. My Heading" in result
    assert "h2. Sub-section" in result


@pytest.mark.parametrize(
    "marker",
    ["{code:python}", "{noformat}", "{panel:title=Details}"],
)
def test_jira_macro_marker_preserves_ordered_list(preprocessor_with_jira, marker):
    """Valid Jira block macros identify Jira wiki input."""
    jira_wiki = f"{marker}\n# First item"

    result = preprocessor_with_jira.markdown_to_jira(jira_wiki)

    assert result == jira_wiki


@pytest.mark.parametrize("lookalike", ["{codebase}", "{noformatting}", "{panelist}"])
def test_jira_macro_lookalike_does_not_suppress_heading_conversion(
    preprocessor_with_jira,
    lookalike,
):
    """Words that start like Jira macros remain ordinary Markdown text."""
    markdown = f"{lookalike}\n# Heading"

    result = preprocessor_with_jira.markdown_to_jira(markdown)

    assert result == f"{lookalike}\nh1. Heading"


def test_jira_marker_in_fenced_code_does_not_suppress_heading_conversion(
    preprocessor_with_jira,
):
    """Jira examples in Markdown code fences do not change input detection."""
    markdown = "```\n{panel}\n```\n\n# Heading"

    result = preprocessor_with_jira.markdown_to_jira(markdown)

    assert "{panel}" in result
    assert "h1. Heading" in result
    assert "# Heading" not in result


# Language mapping tests for code blocks (issue #669)


def test_normalize_code_language_valid_jira_languages(preprocessor_with_jira):
    """Test that valid JIRA languages pass through unchanged."""
    # Official JIRA-supported languages should be returned as-is (lowercase)
    # Source: https://jira.atlassian.com/browse/JRASERVER-21067
    assert preprocessor_with_jira._normalize_code_language("python") == "python"
    assert preprocessor_with_jira._normalize_code_language("java") == "java"
    assert preprocessor_with_jira._normalize_code_language("javascript") == "javascript"
    assert preprocessor_with_jira._normalize_code_language("bash") == "bash"
    assert preprocessor_with_jira._normalize_code_language("sql") == "sql"
    assert preprocessor_with_jira._normalize_code_language("xml") == "xml"
    assert preprocessor_with_jira._normalize_code_language("json") == "json"
    assert preprocessor_with_jira._normalize_code_language("go") == "go"
    assert preprocessor_with_jira._normalize_code_language("ruby") == "ruby"
    assert preprocessor_with_jira._normalize_code_language("none") == "none"


def test_normalize_code_language_case_insensitive(preprocessor_with_jira):
    """Test that language normalization is case-insensitive."""
    assert preprocessor_with_jira._normalize_code_language("Python") == "python"
    assert preprocessor_with_jira._normalize_code_language("JAVA") == "java"
    assert preprocessor_with_jira._normalize_code_language("JavaScript") == "javascript"
    assert preprocessor_with_jira._normalize_code_language("BASH") == "bash"


def test_normalize_code_language_mapped_languages(preprocessor_with_jira):
    """Test that unsupported languages map to their closest JIRA equivalent."""
    # Dockerfile → bash (similar syntax)
    assert preprocessor_with_jira._normalize_code_language("dockerfile") == "bash"
    assert preprocessor_with_jira._normalize_code_language("docker") == "bash"

    # TypeScript/JSX → javascript
    assert preprocessor_with_jira._normalize_code_language("typescript") == "javascript"
    assert preprocessor_with_jira._normalize_code_language("ts") == "javascript"
    assert preprocessor_with_jira._normalize_code_language("tsx") == "javascript"
    assert preprocessor_with_jira._normalize_code_language("jsx") == "javascript"

    # Kotlin → java (JVM-based)
    assert preprocessor_with_jira._normalize_code_language("kotlin") == "java"
    assert preprocessor_with_jira._normalize_code_language("kt") == "java"

    # Build files → bash
    assert preprocessor_with_jira._normalize_code_language("makefile") == "bash"
    assert preprocessor_with_jira._normalize_code_language("make") == "bash"


@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("csharp", "c#"),
        ("cs", "c#"),
        ("objective-c", "objc"),
        ("py", "python"),
        ("rb", "ruby"),
        ("yml", "yaml"),
    ],
)
def test_normalize_code_language_jira_aliases(
    preprocessor_with_jira, language, expected
):
    """Test markdown aliases map to formatter tags accepted by Jira."""
    assert preprocessor_with_jira._normalize_code_language(language) == expected


def test_normalize_code_language_unmapped_returns_none(preprocessor_with_jira):
    """Test that unmapped languages return None for plain {code} blocks."""
    # Languages with no good JIRA alternative should return None
    assert preprocessor_with_jira._normalize_code_language("rust") is None
    assert preprocessor_with_jira._normalize_code_language("toml") is None
    assert preprocessor_with_jira._normalize_code_language("markdown") is None
    assert preprocessor_with_jira._normalize_code_language("unknownlang") is None
    assert preprocessor_with_jira._normalize_code_language("zig") is None


def test_normalize_code_language_empty_input(preprocessor_with_jira):
    """Test that empty/None language returns None."""
    assert preprocessor_with_jira._normalize_code_language("") is None
    assert preprocessor_with_jira._normalize_code_language(None) is None


def test_markdown_to_jira_code_block_valid_language(preprocessor_with_jira):
    """Test code block conversion with valid JIRA language."""
    markdown = """```python
def hello():
    print("Hello World")
```"""
    result = preprocessor_with_jira.markdown_to_jira(markdown)
    assert "{code:python}" in result
    assert "def hello():" in result
    assert "{code}" in result


def test_markdown_to_jira_code_block_preserves_newline_after_opener(
    preprocessor_with_jira,
):
    """Test fenced code content starts on the line after the Jira opener."""
    markdown = "```python\nprint('hello')\n```"

    assert preprocessor_with_jira.markdown_to_jira(markdown) == (
        "{code:python}\nprint('hello')\n{code}"
    )


@pytest.mark.parametrize("language", ["c#", "c++"])
def test_markdown_to_jira_code_block_accepts_nonword_language_tags(
    preprocessor_with_jira, language
):
    """Test Jira formatter tags containing punctuation remain fenced blocks."""
    markdown = f"```{language}\nvoid Run() {{}}\n```"

    assert preprocessor_with_jira.markdown_to_jira(markdown) == (
        f"{{code:{language}}}\nvoid Run() {{}}\n{{code}}"
    )


def test_markdown_to_jira_invalid_jira_language_falls_back_to_plain_code(
    preprocessor_with_jira,
):
    """Test formatter tags Jira rejects fall back to an untyped code macro."""
    markdown = "```coldfusion\nwriteOutput('hello')\n```"

    assert preprocessor_with_jira.markdown_to_jira(markdown) == (
        "{code}\nwriteOutput('hello')\n{code}"
    )


def test_markdown_to_jira_code_block_dockerfile_maps_to_bash(preprocessor_with_jira):
    """Test that dockerfile code blocks map to bash (issue #669)."""
    markdown = """```dockerfile
FROM ubuntu:22.04
RUN apt-get update
CMD ["/bin/bash"]
```"""
    result = preprocessor_with_jira.markdown_to_jira(markdown)
    assert "{code:bash}" in result
    assert "FROM ubuntu:22.04" in result
    assert "{code}" in result


def test_markdown_to_jira_code_block_typescript_maps_to_javascript(
    preprocessor_with_jira,
):
    """Test that typescript code blocks map to javascript."""
    markdown = """```typescript
interface User {
    name: string;
    age: number;
}
```"""
    result = preprocessor_with_jira.markdown_to_jira(markdown)
    assert "{code:javascript}" in result
    assert "interface User" in result


def test_markdown_to_jira_code_block_jsx_maps_to_javascript(preprocessor_with_jira):
    """Test that jsx code blocks map to javascript (issue #669)."""
    markdown = """```jsx
const Component = () => {
  return <div>Hello</div>;
}
```"""
    result = preprocessor_with_jira.markdown_to_jira(markdown)
    assert "{code:javascript}" in result
    assert "const Component" in result


def test_markdown_to_jira_code_block_unmapped_language_plain(preprocessor_with_jira):
    """Test that unmapped languages produce plain {code} blocks."""
    markdown = """```rust
fn main() {
    println!("Hello, world!");
}
```"""
    result = preprocessor_with_jira.markdown_to_jira(markdown)
    # Should produce {code} without language specifier
    assert "{code}" in result
    assert "{code:rust}" not in result
    assert "fn main()" in result


def test_markdown_to_jira_code_block_no_language_plain(preprocessor_with_jira):
    """Test that code blocks without language produce plain {code}."""
    markdown = """```
plain text code
no syntax highlighting
```"""
    result = preprocessor_with_jira.markdown_to_jira(markdown)
    assert "{code}" in result
    # Should not have any language specifier
    assert "{code:" not in result
    assert "plain text code" in result


def test_markdown_to_jira_multiple_code_blocks_mixed_languages(preprocessor_with_jira):
    """Test multiple code blocks with different language mappings."""
    markdown = """
Python code:
```python
print("hello")
```

Dockerfile:
```dockerfile
FROM alpine
```

Unknown language:
```unknownlang
some code
```
"""
    result = preprocessor_with_jira.markdown_to_jira(markdown)
    assert "{code:python}" in result
    assert "{code:bash}" in result  # dockerfile mapped to bash
    assert 'print("hello")' in result
    assert "FROM alpine" in result
    assert "some code" in result


# Confluence ac:image tag processing tests


class TestSetextHeadings:
    """Setext headings must not swallow blank lines (issue #1587)."""

    def test_horizontal_rule_after_blank_line_is_preserved(
        self, preprocessor_with_jira
    ):
        """`----` on its own line is a horizontal rule, not an empty heading."""
        result = preprocessor_with_jira.markdown_to_jira("before\n\n----\n\nafter")
        assert "h2." not in result
        assert "----" in result
        assert result == "before\n\n----\n\nafter"

    def test_horizontal_rule_at_start_of_text_is_preserved(
        self, preprocessor_with_jira
    ):
        """A leading rule has no preceding line to consume."""
        result = preprocessor_with_jira.markdown_to_jira("----\n\nafter")
        assert "h2." not in result
        assert result.startswith("----")

    def test_whitespace_only_line_is_not_a_heading(self, preprocessor_with_jira):
        """A line of spaces is not heading text either."""
        result = preprocessor_with_jira.markdown_to_jira("before\n   \n----\nafter")
        assert "h2." not in result
        assert "----" in result

    def test_setext_h2_still_converts(self, preprocessor_with_jira):
        """The legitimate `text` over `---` heading is unaffected."""
        result = preprocessor_with_jira.markdown_to_jira("My Heading\n---\nbody")
        assert "h2. My Heading" in result

    def test_setext_h1_still_converts(self, preprocessor_with_jira):
        """The legitimate `text` over `===` heading is unaffected."""
        result = preprocessor_with_jira.markdown_to_jira("My Heading\n===\nbody")
        assert "h1. My Heading" in result

    def test_rule_directly_under_text_is_still_a_heading(self, preprocessor_with_jira):
        """No blank line means it is a setext underline, per CommonMark."""
        result = preprocessor_with_jira.markdown_to_jira("Some text\n----\nbody")
        assert "h2. Some text" in result


class TestImageProcessing:
    """Tests for Confluence ac:image tag processing."""

    @pytest.fixture
    def preprocessor(self):
        return ConfluencePreprocessor(base_url="https://example.net")

    @pytest.mark.parametrize(
        "test_id, html, content_id, attachments, expected",
        [
            pytest.param(
                "ri-attachment-basic",
                '<ac:image><ri:attachment ri:filename="shot.png"/></ac:image>',
                "123",
                None,
                "![shot.png](https://example.net/download/attachments/123/shot.png)",
                id="ri-attachment-basic",
            ),
            pytest.param(
                "ri-url-basic",
                '<ac:image><ri:url ri:value="https://cdn/logo.png"/></ac:image>',
                "",
                None,
                "![logo.png](https://cdn/logo.png)",
                id="ri-url-basic",
            ),
            pytest.param(
                "width-attr",
                '<ac:image ac:width="600"><ri:attachment ri:filename="d.png"/></ac:image>',
                "123",
                None,
                "![d.png]",
                id="width-attr",
            ),
            pytest.param(
                "mixed-content",
                '<p>Text</p><ac:image><ri:attachment ri:filename="x.png"/></ac:image><p>More</p>',
                "123",
                None,
                "x.png",
                id="mixed-content",
            ),
            pytest.param(
                "no-content-id",
                '<ac:image><ri:attachment ri:filename="test.png"/></ac:image>',
                "",
                None,
                "![test.png](test.png)",
                id="no-content-id",
            ),
            pytest.param(
                "attachment-lookup",
                '<ac:image><ri:attachment ri:filename="doc.png"/></ac:image>',
                "123",
                [
                    {
                        "title": "doc.png",
                        "_links": {"download": "/download/attachments/123/doc.png"},
                    }
                ],
                "![doc.png](https://example.net/download/attachments/123/doc.png)",
                id="attachment-lookup",
            ),
            pytest.param(
                "filename-spaces",
                '<ac:image><ri:attachment ri:filename="Screen Shot 2024.png"/></ac:image>',
                "123",
                None,
                "Screen%20Shot%202024.png",
                id="filename-spaces",
            ),
            pytest.param(
                "unknown-inner",
                "<ac:image><ri:unknown/></ac:image>",
                "123",
                None,
                "[unsupported image]",
                id="unknown-inner",
            ),
            pytest.param(
                "no-image-tags",
                "<p>Normal content</p>",
                "123",
                None,
                "Normal content",
                id="no-image-tags",
            ),
        ],
    )
    def test_image_processing(
        self,
        preprocessor,
        test_id: str,
        html: str,
        content_id: str,
        attachments: list[dict] | None,
        expected: str,
    ):
        """Test ac:image tag processing with various inputs."""
        _, markdown = preprocessor.process_html_content(
            html,
            content_id=content_id,
            attachments=attachments,
        )
        assert expected in markdown

    def test_width_attr_in_img(self, preprocessor):
        """Verify width attribute is preserved in the img tag."""
        html = (
            '<ac:image ac:width="600"><ri:attachment ri:filename="d.png"/></ac:image>'
        )
        processed_html, _ = preprocessor.process_html_content(html, content_id="123")
        assert 'width="600"' in processed_html

    def test_mixed_content_has_all_parts(self, preprocessor):
        """Verify mixed content retains both text and image."""
        html = '<p>Text</p><ac:image><ri:attachment ri:filename="x.png"/></ac:image><p>More</p>'
        _, markdown = preprocessor.process_html_content(html, content_id="123")
        assert "Text" in markdown
        assert "x.png" in markdown
        assert "More" in markdown

    def test_attachment_lookup_uses_download_url(self, preprocessor):
        """Verify attachment lookup prefers _links.download over fallback."""
        attachments = [
            {
                "title": "doc.png",
                "_links": {"download": "/download/attachments/123/doc.png"},
            }
        ]
        html = '<ac:image><ri:attachment ri:filename="doc.png"/></ac:image>'
        _, markdown = preprocessor.process_html_content(
            html, content_id="123", attachments=attachments
        )
        # Should use the download link, not the fallback construction
        assert "/download/attachments/123/doc.png" in markdown

    def test_cross_page_attachment_uses_filename_fallback(self, preprocessor):
        """Cross-page ri:attachment should not use current page's content_id."""
        html = (
            "<ac:image>"
            '<ri:attachment ri:filename="img.png">'
            '<ri:page ri:content-title="Other Page" ri:space-key="X"/>'
            "</ri:attachment>"
            "</ac:image>"
        )
        _, markdown = preprocessor.process_html_content(html, content_id="999")
        # Should NOT contain /999/ (wrong page ID); should fall back to
        # filename-only reference since we can't resolve the other page
        assert "/999/" not in markdown
        assert "![img.png](img.png)" in markdown

    def test_backward_compatibility(self, preprocessor):
        """Ensure existing calls without new params still work."""
        html = "<p>Simple text</p>"
        processed_html, processed_markdown = preprocessor.process_html_content(html)
        assert "Simple text" in processed_markdown


# Issue #1052 - {panel} blocks drop links during wiki-to-markdown conversion


class TestPanelBlocks:
    """Tests for {panel} block conversion and bare link handling."""

    @pytest.fixture
    def preprocessor(self):
        return JiraPreprocessor(base_url="https://example.atlassian.net")

    @pytest.mark.parametrize(
        "test_id, input_text, expected_present, expected_absent",
        [
            pytest.param(
                "panel-bare-url",
                "{panel:title=Spec}[https://example.com]{panel}",
                ["**Spec**", "https://example.com"],
                ["{panel"],
                id="panel-bare-url",
            ),
            pytest.param(
                "panel-named-link",
                "{panel:title=Spec}[Link Text|https://example.com]{panel}",
                ["**Spec**", "[Link Text](https://example.com)"],
                ["{panel"],
                id="panel-named-link",
            ),
            pytest.param(
                "panel-no-title",
                "{panel}some content{panel}",
                ["some content"],
                ["{panel"],
                id="panel-no-title",
            ),
            pytest.param(
                "panel-extra-params",
                "{panel:borderColor=#ccc|title=Info}text{panel}",
                ["**Info**", "text"],
                ["{panel"],
                id="panel-extra-params",
            ),
            pytest.param(
                "panel-multiline",
                "{panel:title=Notes}line one\nline two{panel}",
                ["line one", "line two"],
                ["{panel"],
                id="panel-multiline",
            ),
            pytest.param(
                "multiple-panels",
                "{panel:title=A}content A{panel}\n{panel:title=B}content B{panel}",
                ["**A**", "content A", "**B**", "content B"],
                ["{panel"],
                id="multiple-panels",
            ),
        ],
    )
    def test_panel_conversion(
        self,
        preprocessor,
        test_id: str,
        input_text: str,
        expected_present: list[str],
        expected_absent: list[str],
    ):
        """Test {panel} block conversion to markdown."""
        result = preprocessor.jira_to_markdown(input_text)
        for expected in expected_present:
            assert expected in result, f"[{test_id}] Expected '{expected}' in: {result}"
        for absent in expected_absent:
            assert absent not in result, (
                f"[{test_id}] Unexpected '{absent}' in: {result}"
            )

    def test_panel_full_pipeline(self, preprocessor):
        """Test panel with URL link through the full clean_jira_text pipeline (the reported bug)."""
        input_text = "{panel:title=Spec}[https://example.com]{panel}"
        result = preprocessor.clean_jira_text(input_text)
        assert "https://example.com" in result, f"URL dropped in pipeline: {result}"

    def test_bare_link_without_panel(self, preprocessor):
        """Test bare [url] link is preserved outside panels too."""
        result = preprocessor.jira_to_markdown("[https://example.com] more text")
        assert "https://example.com" in result, f"URL dropped: {result}"


# Code block placeholder protection tests


class TestCodeBlockProtection:
    """Tests for code block content protection via placeholder extraction."""

    @pytest.fixture
    def preprocessor(self):
        return JiraPreprocessor(base_url="https://example.atlassian.net")

    @pytest.mark.parametrize(
        "test_id, input_text, expected_in_fence, description",
        [
            pytest.param(
                "quote-in-code",
                "{code}{quote}quoted{quote}{code}",
                "{quote}quoted{quote}",
                "Quote not converted inside code",
                id="quote-in-code",
            ),
            pytest.param(
                "color-in-code",
                "{code}{color:red}text{color}{code}",
                "{color:red}text{color}",
                "Color not converted inside code",
                id="color-in-code",
            ),
            pytest.param(
                "panel-in-code",
                "{code}{panel:title=X}content{panel}{code}",
                "{panel:title=X}content{panel}",
                "Panel not converted inside code",
                id="panel-in-code",
            ),
            pytest.param(
                "noformat-with-quote",
                "{noformat}{quote}q{quote}{noformat}",
                "{quote}q{quote}",
                "Quote not converted inside noformat",
                id="noformat-with-quote",
            ),
            pytest.param(
                "code-with-lang",
                "{code:python}{quote}q{quote}{code}",
                "{quote}q{quote}",
                "Language preserved, content literal",
                id="code-with-lang",
            ),
            pytest.param(
                "mixed-outside-inside",
                "{quote}real quote{quote}\n{code}{quote}not a quote{quote}{code}",
                "{quote}not a quote{quote}",
                "Outside converted, inside preserved",
                id="mixed-outside-inside",
            ),
        ],
    )
    def test_jira_to_markdown_code_block_preserves_content(
        self,
        preprocessor,
        test_id: str,
        input_text: str,
        expected_in_fence: str,
        description: str,
    ):
        """Test that markup inside {code}/{noformat} is not converted."""
        result = preprocessor.jira_to_markdown(input_text)
        assert "```" in result, f"[{test_id}] No code fence in: {result}"
        fence_pattern = r"```(?:\w*)\n([\s\S]*?)\n```"
        fence_match = re.search(fence_pattern, result)
        assert fence_match, (
            f"[{test_id}] Could not extract fence content from: {result}"
        )
        fence_content = fence_match.group(1)
        assert expected_in_fence in fence_content, (
            f"[{test_id}] Expected '{expected_in_fence}' "
            f"inside fence, got: '{fence_content}'"
        )

    def test_inline_code_inside_code_block_preserved(self, preprocessor):
        """Test that {{inline}} inside {code} blocks is preserved."""
        input_text = "{code}use {{var}} here{code}"
        result = preprocessor.jira_to_markdown(input_text)
        assert "```" in result
        # The {{var}} should appear as literal text, not
        # converted to backtick inline code
        fence_match = re.search(r"```\n([\s\S]*?)\n```", result)
        assert fence_match
        assert "{{var}}" in fence_match.group(1)

    def test_round_trip_preserves_code_block(self, preprocessor):
        """Test jira->md->jira round-trip preserves code content."""
        jira_input = "{code:python}# comment\nprint('hi'){code}"
        md = preprocessor.jira_to_markdown(jira_input)
        assert "```python" in md
        assert "# comment" in md
        jira_output = preprocessor.markdown_to_jira(md)
        assert "{code:python}" in jira_output
        assert "# comment" in jira_output
        assert "print('hi')" in jira_output

    def test_quote_wrapping_code_loses_blockquote_on_inner_lines(
        self,
        preprocessor,
    ):
        """Document trade-off: {quote} around {code} loses blockquote context.

        Placeholder extraction protects code content from markup
        corruption, but the {quote} handler cannot reach inside the
        already-extracted block.  The opening fence line may carry
        "> " while inner code lines do not.  This is the expected
        (intentional) behavior.
        """
        result = preprocessor.jira_to_markdown("{quote}{code}x = 1{code}{quote}")
        # Code content is preserved literally
        assert "x = 1" in result
        # Code fence is present
        assert "```" in result
        # The opening fence gets blockquote prefix from {quote}
        assert "> ```" in result
        # Inner code line does NOT get blockquote prefix -- this
        # is the known trade-off of placeholder-based protection.
        lines = result.strip().splitlines()
        code_lines = [ln for ln in lines if ln.strip() and "```" not in ln]
        for ln in code_lines:
            assert not ln.startswith("> "), (
                f"Inner code line unexpectedly blockquoted: {ln!r}"
            )


class TestHtmlConversionCodeProtection:
    """Tests that _convert_html_to_markdown protects code spans from HTML parsing.

    When markdown code spans contain angle brackets (e.g. `<script>`),
    BeautifulSoup must not interpret them as HTML tags.
    """

    @pytest.fixture
    def preprocessor(self):
        return JiraPreprocessor(base_url="https://example.atlassian.net")

    # --- End-to-end tests via clean_jira_text (Jira markup → markdown) ---

    @pytest.mark.parametrize(
        "jira_input, expected_substr",
        [
            pytest.param(
                "{{npm run <script>}}",
                "`npm run <script>`",
                id="inline-script-tag",
            ),
            pytest.param(
                "{{<div>content</div>}}",
                "`<div>content</div>`",
                id="inline-div-tag",
            ),
            pytest.param(
                "{{List<String>}}",
                "`List<String>`",
                id="inline-generic",
            ),
            pytest.param(
                "{code:html}\n<script>alert(1)</script>\n{code}",
                "<script>alert(1)</script>",
                id="fenced-html",
            ),
            pytest.param(
                "{{<b>not bold</b>}} and <b>real bold</b>",
                "`<b>not bold</b>`",
                id="mixed-code-and-html",
            ),
            pytest.param(
                "{{<Tag>}} and {{<Elem>}}",
                "`<Tag>`",
                id="multiple-inline",
            ),
            pytest.param(
                "{{npm run <script>}} entries in {{package.json}}. More content.",
                "More content",
                id="text-after-preserved",
            ),
        ],
    )
    def test_clean_jira_text_preserves_code_with_angle_brackets(
        self,
        preprocessor,
        jira_input: str,
        expected_substr: str,
    ):
        """End-to-end: Jira markup with angle brackets in code spans."""
        result = preprocessor.clean_jira_text(jira_input)
        assert expected_substr in result, f"Expected '{expected_substr}' in: {result!r}"

    def test_mixed_code_and_html_converts_real_html(self, preprocessor):
        """Real HTML outside code spans should still be converted."""
        result = preprocessor.clean_jira_text(
            "{{<b>not bold</b>}} and <b>real bold</b>"
        )
        assert "**real bold**" in result

    # --- Direct _convert_html_to_markdown tests (markdown input) ---

    @pytest.mark.parametrize(
        "md_input, expected_substr",
        [
            pytest.param(
                "`npm run <script>`",
                "`npm run <script>`",
                id="backtick-script",
            ),
            pytest.param(
                "```html\n<script>alert(1)</script>\n```",
                "<script>alert(1)</script>",
                id="fenced-block-script",
            ),
            pytest.param(
                "```\n<b>code</b>\n```\n<b>bold</b>",
                "<b>code</b>",
                id="fenced-plus-real-html",
            ),
            pytest.param(
                "Hello <b>world</b>",
                "**world**",
                id="no-code-html-still-converted",
            ),
        ],
    )
    def test_convert_html_to_markdown_protects_code(
        self,
        preprocessor,
        md_input: str,
        expected_substr: str,
    ):
        """Direct test of _convert_html_to_markdown with markdown code spans."""
        result = preprocessor._convert_html_to_markdown(md_input)
        assert expected_substr in result, f"Expected '{expected_substr}' in: {result!r}"


class TestConfluenceMacroParameterLeak:
    """Macro parameter values must not leak into Markdown output."""

    @staticmethod
    def _markdown(html: str) -> str:
        from mcp_atlassian.preprocessing.base import BasePreprocessor

        _, markdown = BasePreprocessor(
            base_url="https://confluence.example.com"
        ).process_html_content(html)
        return markdown

    def test_panel_drops_params_keeps_title(self):
        html = (
            '<ac:structured-macro ac:name="panel" ac:schema-version="1">'
            '<ac:parameter ac:name="borderColor">#deebff</ac:parameter>'
            '<ac:parameter ac:name="bgColor">#f4f5f7</ac:parameter>'
            '<ac:parameter ac:name="borderWidth">1</ac:parameter>'
            '<ac:parameter ac:name="title">Title</ac:parameter>'
            "<ac:rich-text-body><p>Panel body</p></ac:rich-text-body>"
            "</ac:structured-macro>"
        )
        markdown = self._markdown(html)

        assert markdown == "> **Title**\n>\n> Panel body"

    def test_info_no_title_blockquote(self):
        html = (
            '<ac:structured-macro ac:name="info">'
            '<ac:parameter ac:name="icon">true</ac:parameter>'
            "<ac:rich-text-body><p>Heads up</p></ac:rich-text-body>"
            "</ac:structured-macro>"
        )

        assert self._markdown(html) == "> Heads up"

    def test_status_keeps_label(self):
        html = (
            "<p>State: "
            '<ac:structured-macro ac:name="status" ac:schema-version="1">'
            '<ac:parameter ac:name="colour">Blue</ac:parameter>'
            '<ac:parameter ac:name="title">IN PROGRESS</ac:parameter>'
            "</ac:structured-macro> since Monday</p>"
        )
        markdown = self._markdown(html)

        assert markdown == "State: [IN PROGRESS] since Monday"

    def test_nested_panel_titles(self):
        html = (
            '<ac:structured-macro ac:name="panel">'
            '<ac:parameter ac:name="title">Outer</ac:parameter>'
            "<ac:rich-text-body>"
            '<ac:structured-macro ac:name="panel">'
            '<ac:parameter ac:name="bgColor">#fff</ac:parameter>'
            '<ac:parameter ac:name="title">Inner</ac:parameter>'
            "<ac:rich-text-body><p>Deep</p></ac:rich-text-body>"
            "</ac:structured-macro>"
            "</ac:rich-text-body>"
            "</ac:structured-macro>"
        )
        assert self._markdown(html) == ("> **Outer**\n>\n> > **Inner**\n> >\n> > Deep")

    def test_code_in_panel_fenced(self):
        html = (
            '<ac:structured-macro ac:name="panel">'
            '<ac:parameter ac:name="bgColor">#f4f5f7</ac:parameter>'
            "<ac:rich-text-body>"
            '<ac:structured-macro ac:name="code">'
            '<ac:parameter ac:name="language">text</ac:parameter>'
            "<ac:plain-text-body><![CDATA[print(1)]]></ac:plain-text-body>"
            "</ac:structured-macro>"
            "</ac:rich-text-body>"
            "</ac:structured-macro>"
        )
        markdown = self._markdown(html)

        assert markdown == "> ```text\n> print(1)\n> ```"
        assert "#f4f5f7" not in markdown

    def test_bodyless_macro_placeholder(self):
        html = (
            "<p>Before</p>"
            '<ac:structured-macro ac:name="toc">'
            '<ac:parameter ac:name="maxLevel">3</ac:parameter>'
            "</ac:structured-macro>"
        )
        markdown = self._markdown(html)

        assert markdown == "Before\n\n[toc macro]"

    def test_plain_body_kept(self):
        html = (
            '<ac:structured-macro ac:name="html">'
            '<ac:parameter ac:name="atlassian-macro-output-type">BLOCK</ac:parameter>'
            "<ac:plain-text-body><![CDATA[raw text here]]></ac:plain-text-body>"
            "</ac:structured-macro>"
        )

        assert self._markdown(html) == "raw text here"

    def test_expand_keeps_body(self):
        html = (
            '<ac:structured-macro ac:name="expand">'
            '<ac:parameter ac:name="title">More</ac:parameter>'
            "<ac:rich-text-body><p>Hidden text</p></ac:rich-text-body>"
            "</ac:structured-macro>"
        )
        assert self._markdown(html) == "**More**\n\nHidden text"

    def test_jira_macro_keeps_key(self):
        html = (
            "<p>See "
            '<ac:structured-macro ac:name="jira">'
            '<ac:parameter ac:name="server">System JIRA</ac:parameter>'
            '<ac:parameter ac:name="key">KAN-12</ac:parameter>'
            "</ac:structured-macro> for details.</p>"
        )
        assert self._markdown(html) == "See [KAN-12] for details."

    def test_jira_jql_keeps_query(self):
        html = (
            '<ac:structured-macro ac:name="jira">'
            '<ac:parameter ac:name="server">System JIRA</ac:parameter>'
            '<ac:parameter ac:name="columns">key,summary</ac:parameter>'
            '<ac:parameter ac:name="jqlQuery">project = KAN</ac:parameter>'
            "</ac:structured-macro>"
        )
        assert self._markdown(html) == "[jira: project = KAN]"

    def test_resource_ref_kept(self):
        include_html = (
            '<ac:structured-macro ac:name="include">'
            '<ac:parameter ac:name="">'
            '<ac:link><ri:page ri:content-title="Runbook"/></ac:link>'
            "</ac:parameter>"
            "</ac:structured-macro>"
        )
        file_html = (
            '<ac:structured-macro ac:name="view-file">'
            '<ac:parameter ac:name="height">250</ac:parameter>'
            '<ac:parameter ac:name="name">'
            '<ri:attachment ri:filename="spec.pdf"/>'
            "</ac:parameter>"
            "</ac:structured-macro>"
        )
        assert self._markdown(include_html) == "[include: Runbook]"
        assert self._markdown(file_html) == "[view-file: spec.pdf]"


def _counting_user_client() -> MagicMock:
    client = MagicMock()
    client.get_user_details_by_accountid.side_effect = lambda ident: {
        "displayName": f"Name {ident}"
    }
    client.get_user_details_by_userkey.side_effect = lambda ident: {
        "displayName": f"Key {ident}"
    }
    client.get_user_details_by_username.side_effect = lambda ident: {
        "displayName": f"User {ident}"
    }
    return client


def test_repeated_user_mentions_are_looked_up_once():
    """Many mentions and profile macros of one user cost one lookup per kind."""
    mention = '<ac:link><ri:user ri:account-id="acct-1" /></ac:link>'
    macro = (
        '<ac:structured-macro ac:name="profile"><ac:parameter ac:name="user">'
        '<ri:user ri:account-id="acct-1" /></ac:parameter></ac:structured-macro>'
    )
    userkey = '<ac:link><ri:user ri:userkey="key-1" /></ac:link>'
    html = "<p>" + mention * 10 + macro * 10 + userkey * 10 + "</p>"
    client = _counting_user_client()

    _, markdown = ConfluencePreprocessor(
        base_url="https://wiki.example.test"
    ).process_html_content(html, confluence_client=client)

    assert client.get_user_details_by_accountid.call_count == 1
    assert client.get_user_details_by_userkey.call_count == 1
    assert markdown.count("@Name acct-1") == 20
    assert markdown.count("@Key key-1") == 10


@pytest.mark.parametrize("cloud", [True, False])
def test_legacy_mentions_only_query_username_and_key_on_server(cloud: bool) -> None:
    client = _counting_user_client()
    client.cloud = cloud
    html = (
        '<p><ac:link><ri:user ri:userkey="old" /></ac:link> '
        '<ac:link><ri:user ri:username="bob" /></ac:link> '
        '<ac:link><ri:user ri:account-id="id" ri:userkey="old" /></ac:link> '
        '<ac:structured-macro ac:name="profile"><ac:parameter ac:name="user">'
        '<ri:user ri:username="bob" /></ac:parameter></ac:structured-macro></p>'
    )

    url = "https://example.atlassian.net/wiki" if cloud else "https://wiki.example.test"
    _, text = ConfluencePreprocessor(url).process_html_content(
        html, confluence_client=client
    )

    client.get_user_details_by_accountid.assert_called_once_with("id")
    assert "@Name id" in text
    if cloud:
        client.get_user_details_by_userkey.assert_not_called()
        client.get_user_details_by_username.assert_not_called()
        assert r"@user\_old" in text and "@bob" in text
        assert "User Profile: bob" in text
    else:
        client.get_user_details_by_userkey.assert_called_once_with("old")
        client.get_user_details_by_username.assert_called_once_with("bob")
        assert "@Key old" in text and text.count("@User bob") == 2


def test_distinct_user_lookups_per_document_are_capped():
    """Past the cap, mentions keep their stored identifier and cost nothing."""
    from mcp_atlassian.preprocessing.base import MAX_USER_LOOKUPS_PER_CALL

    count = MAX_USER_LOOKUPS_PER_CALL + 25
    html = (
        "<p>"
        + "".join(
            f'<ac:link><ri:user ri:account-id="acct-{i}" /></ac:link> '
            for i in range(count)
        )
        + "</p>"
    )
    client = _counting_user_client()

    _, markdown = ConfluencePreprocessor(
        base_url="https://wiki.example.test"
    ).process_html_content(html, confluence_client=client)

    assert client.get_user_details_by_accountid.call_count == (
        MAX_USER_LOOKUPS_PER_CALL
    )
    assert "@Name acct-0" in markdown
    assert f"@user\\_acct-{count - 1}" in markdown


@pytest.mark.security_regression
@pytest.mark.parametrize("language", ["plantuml", "mermaid"])
def test_diagram_blocks_never_start_a_renderer(monkeypatch, tmp_path, language):
    """A fenced diagram block becomes a code macro even when a renderer is
    available on the host; no external program is started."""
    import subprocess

    started: list[object] = []

    class NoPopen:
        def __init__(self, *args: object, **kwargs: object) -> None:
            started.append(args)
            raise AssertionError("an external program was started")

    monkeypatch.setenv("PLANTUML_CMD", str(tmp_path / "plantuml"))
    monkeypatch.setattr(subprocess, "Popen", NoPopen)
    preprocessor = ConfluencePreprocessor(base_url="https://example.atlassian.net")
    markdown = f"# Title\n\n```{language}\n@startuml\nA -> B\n@enduml\n```\n"

    storage = preprocessor.markdown_to_confluence_storage(markdown)

    assert started == []
    assert 'ac:name="code"' in storage
    assert "A -> B" in storage
    assert "<h1>Title</h1>" in storage


# --- One Markdown converter per Confluence conversion ----------------------

_CONVERSION_DOCUMENTS = {
    "paragraphs": lambda i: "\n\n".join(
        f"Paragraph {i}.{n} with *text*." for n in range(150)
    ),
    "list_and_table": lambda i: (
        "\n".join(f"- item {i}.{n}" for n in range(80))
        + "\n\n| a | b |\n|---|---|\n"
        + "".join(f"| {i} | {n} |\n" for n in range(80))
    ),
    "footnotes": lambda i: (
        f"Claim {i}[^a] and more[^b].\n\n[^a]: note a{i}\n[^b]: note b{i}\n"
    ),
}


@pytest.mark.parametrize("threads", [2, 8])
def test_concurrent_markdown_conversions_match_sequential(threads: int) -> None:
    preprocessor = ConfluencePreprocessor(base_url="https://example.invalid/wiki")
    kinds = list(_CONVERSION_DOCUMENTS.values())
    # Each thread converts every kind of document, each with its own text.
    documents = [
        [kind(thread * len(kinds) + n) for n, kind in enumerate(kinds)]
        for thread in range(threads)
    ]
    expected = [
        [preprocessor.markdown_to_confluence_storage(d) for d in docs]
        for docs in documents
    ]
    barrier = threading.Barrier(threads, timeout=60)
    mismatches: list[str] = []

    def convert(thread: int) -> None:
        for round_ in range(20):
            for n, document in enumerate(documents[thread]):
                barrier.wait()
                try:
                    result = preprocessor.markdown_to_confluence_storage(document)
                except Exception as error:  # noqa: BLE001 - reported below
                    mismatches.append(f"thread {thread} round {round_}: {error!r}")
                    continue
                if result != expected[thread][n]:
                    mismatches.append(f"thread {thread} round {round_}: differs")

    workers = [threading.Thread(target=convert, args=(i,)) for i in range(threads)]
    for worker in workers:
        worker.start()
    for worker in workers:
        worker.join()
    assert mismatches == []


def test_markdown_conversion_after_a_failed_conversion_is_unchanged() -> None:
    preprocessor = ConfluencePreprocessor(base_url="https://example.invalid/wiki")
    document = "See [doc](https://x.example).\n\n- a\n- b\n"
    expected = preprocessor.markdown_to_confluence_storage(document)
    try:
        # Deep enough for Python-Markdown to fail with RecursionError.
        preprocessor.markdown_to_confluence_storage("- " * 600 + "a")
    except RecursionError:
        pass
    assert preprocessor.markdown_to_confluence_storage(document) == expected


@pytest.mark.parametrize(
    "markdown",
    [
        "*a* _a_ **a** ***a*** a_b_c **a*b*c** __a__ *a **b** c*",
        "Paragraph with `code`, [link](https://x.example) and ![img](a.png).",
        "# Title\n\n- a\n- b\n  - c\n\n1. one\n2. two\n",
        "| a | b |\n|---|---|\n| *x* | `y` |\n",
        "Claim[^1].\n\n[^1]: note\n",
        "- [ ] task\n- [x] done\n\n> quote\n\n---\n",
        "```py\nprint(1)\n```\n\n~~del~~ ==mark== ^^ins^^ H~2~O x^2^ :smile:",
        "<div>raw <b>html</b></div>\n\n$x^2$ and https://x.example/auto",
        "see https://x.example/a?b=1&c=(2). and www.x.example/p_(q), "
        "http://\u00fc.example/\u00e4! ftp://a.b/c#d <https://x.example/a> "
        "https://b- http://a.b. www.a.b-c_d a@b.example",
        '!!! note "Title"\n    Some *text*.\n\nAfter the admonition.\n',
        # An indented code block right after a fenced one makes superfences
        # write back into blocks[0] (`revert_greedy_fences`), not just pop
        # and insert it -- the one blocks-list mutation `_DequeBlocks` must
        # also support.
        "```\nfenced\n```\n\n    indented code\n",
        # Many blocks of several different kinds in one document, to catch
        # a `_DequeBlocks` bug that only shows up past a handful of blocks.
        ("para\n\n" * 50)
        + ("# heading\n" * 5)
        + ("- item\n" * 10)
        + "\n> quote line\n> quote continued\n\nfinal paragraph.",
        # Headings cut from one block, between other lines that a heading's
        # rest is retested for (paragraph, table, quote, admonition, rule).
        "a\n# h1\nb\n## h2\n|x|y|\n|-|-|\n### h3\n> q\n# h4\n---\n# h5",
        "# h\n!!! note\n    body\n# i\n# j",
        "> a\n# b\n> c\n# d\n",
        # A heading inside a loose list item: its rest is detabbed (#1443).
        "- a\n\n    # h\n    b\n    # i\n\n- c\n",
    ],
)
def test_markdown_to_html_matches_md2conf(markdown: str) -> None:
    assert confluence_markdown_to_html(markdown) == md2conf_markdown_to_html(markdown)


@pytest.mark.parametrize("index", list(range(-8, 9)))
def test_deque_blocks_insert_matches_list(index: int) -> None:
    """No installed block processor inserts anywhere but index 0, but
    ``_DequeBlocks`` stands in for a plain ``list`` generally, so every
    index ``list.insert`` accepts -- including a negative one resolved
    relative to length, not just "anything <= 0 means the front" -- must
    put the new block in the same place.
    """
    reference = ["a", "b", "c"]
    blocks = _DequeBlocks(["a", "b", "c"])
    reference.insert(index, "X")
    blocks.insert(index, "X")
    assert list(blocks) == reference


@pytest.mark.parametrize("index", list(range(-4, 4)))
def test_deque_blocks_pop_matches_list(index: int) -> None:
    """Same as above for ``pop``, including raising ``IndexError`` for an
    out-of-range index rather than clamping it the way ``insert`` does.
    """
    reference = ["a", "b", "c"]
    blocks = _DequeBlocks(["a", "b", "c"])
    try:
        expected: str | None = reference.pop(index)
        expected_error = None
    except IndexError as error:
        expected, expected_error = None, type(error)
    try:
        actual: str | None = blocks.pop(index)
        actual_error = None
    except IndexError as error:
        actual, actual_error = None, type(error)
    assert (actual, actual_error, list(blocks)) == (
        expected,
        expected_error,
        reference,
    )


def _storage(preprocessor: ConfluencePreprocessor, markdown: str) -> str:
    return str(preprocessor.markdown_to_confluence_storage(markdown))


@pytest.mark.parametrize(
    ("two_space", "four_space"),
    [
        ("- outer\n  - inner\n", "- outer\n    - inner\n"),
        (
            "- level 1\n  - level 2\n    - level 3\n",
            "- level 1\n    - level 2\n        - level 3\n",
        ),
        (
            "- outer bullet\n  1. first\n  2. second\n- next bullet\n",
            "- outer bullet\n    1. first\n    2. second\n- next bullet\n",
        ),
        (
            "1. outer\n  - inner\n  - inner two\n2. next\n",
            "1. outer\n    - inner\n    - inner two\n2. next\n",
        ),
        (
            "- a\n  - b\n    - c\n      - d\n",
            "- a\n    - b\n        - c\n            - d\n",
        ),
        ("- a\n   - b\n      - c\n", "- a\n    - b\n        - c\n"),
        ("* a\n  * b\n", "* a\n    * b\n"),
        ("+ a\n  + b\n", "+ a\n    + b\n"),
    ],
)
def test_two_space_nested_lists_match_four_space(
    preprocessor_with_confluence: ConfluencePreprocessor,
    two_space: str,
    four_space: str,
) -> None:
    """CommonMark 2-space nesting converts like 4-space nesting (issue #1910)."""
    assert _storage(preprocessor_with_confluence, two_space) == _storage(
        preprocessor_with_confluence, four_space
    )


def test_two_space_nested_unordered_list_structure(
    preprocessor_with_confluence: ConfluencePreprocessor,
) -> None:
    storage = _storage(preprocessor_with_confluence, "- outer\n  - inner\n")
    assert storage == ("<ul><li><p>outer</p><ul><li><p>inner</p></li></ul></li></ul>")

    three = _storage(
        preprocessor_with_confluence, "- level 1\n  - level 2\n    - level 3\n"
    )
    assert three == (
        "<ul><li><p>level 1</p><ul><li><p>level 2</p>"
        "<ul><li><p>level 3</p></li></ul></li></ul></li></ul>"
    )


def test_two_space_ordered_list_under_bullet(
    preprocessor_with_confluence: ConfluencePreprocessor,
) -> None:
    storage = _storage(
        preprocessor_with_confluence,
        "- outer bullet\n  1. first\n  2. second\n- next bullet\n",
    )
    assert storage == (
        '<ul><li><p>outer bullet</p><ol start="1"><li><p>first</p></li>'
        "<li><p>second</p></li></ol></li><li><p>next bullet</p></li></ul>"
    )


def test_four_space_nested_lists_keep_current_storage(
    preprocessor_with_confluence: ConfluencePreprocessor,
) -> None:
    storage = _storage(
        preprocessor_with_confluence,
        "- outer bullet\n    1. first\n    2. second\n- next bullet\n",
    )
    assert storage == (
        '<ul><li><p>outer bullet</p><ol start="1"><li><p>first</p></li>'
        "<li><p>second</p></li></ol></li><li><p>next bullet</p></li></ul>"
    )

    nested = _storage(preprocessor_with_confluence, "- a\n    - b\n        - c\n")
    assert nested == (
        "<ul><li><p>a</p><ul><li><p>b</p><ul><li><p>c</p></li></ul></li></ul></li></ul>"
    )


def test_multiline_list_items_keep_inline_formatting(
    preprocessor_with_confluence: ConfluencePreprocessor,
) -> None:
    storage = _storage(
        preprocessor_with_confluence,
        "- item with **bold**\n  and *italic* continuation\n  - nested `code`\n",
    )
    assert storage == (
        "<ul><li><p>item with <strong>bold</strong> and "
        "<em>italic</em> continuation</p><ul><li><p>nested "
        "<code>code</code></p></li></ul></li></ul>"
    )

    multiline = _storage(
        preprocessor_with_confluence,
        "- first\n  second line\n  - nested\n    nested cont\n- last\n",
    )
    assert multiline == (
        "<ul><li><p>first second line</p><ul><li><p>nested nested cont"
        "</p></li></ul></li><li><p>last</p></li></ul>"
    )


@pytest.mark.parametrize(
    ("markdown", "expected_code"),
    [
        ("```\n  - item\n  - nested\n```\n", "  - item\n  - nested"),
        ("~~~\n  - item\n~~~\n", "  - item"),
        ("````\n```\n  - item\n```\n````\n", "```\n  - item\n```"),
    ],
)
def test_fenced_code_keeps_two_space_list_markers(
    preprocessor_with_confluence: ConfluencePreprocessor,
    markdown: str,
    expected_code: str,
) -> None:
    storage = _storage(preprocessor_with_confluence, markdown)
    assert "<ul>" not in storage
    assert f"<![CDATA[{expected_code}]]>" in storage


def test_fenced_code_inside_two_space_list_item(
    preprocessor_with_confluence: ConfluencePreprocessor,
) -> None:
    storage = _storage(
        preprocessor_with_confluence,
        "- item\n  ```\n  - not a list\n  ```\n- next\n",
    )
    assert storage.startswith("<ul><li><p>item</p>")
    assert "<![CDATA[- not a list]]>" in storage
    assert "<li><p>next</p></li>" in storage
    assert "<p>- not a list</p>" not in storage


def test_indented_code_and_paragraphs_are_not_rewritten(
    preprocessor_with_confluence: ConfluencePreprocessor,
) -> None:
    code = _storage(
        preprocessor_with_confluence, "text\n\n    - indented code list marker\n"
    )
    assert "<ul>" not in code
    assert "- indented code list marker" in code

    paragraph = _storage(preprocessor_with_confluence, "para\n\n  two space indent\n")
    assert paragraph == "<p>para</p><p>two space indent</p>"

    after_list = _storage(preprocessor_with_confluence, "- a\n  - b\n\npara\n\n  - c\n")
    assert after_list == (
        "<ul><li><p>a</p><ul><li><p>b</p></li></ul></li></ul>"
        "<p>para</p><ul><li><p>c</p></li></ul>"
    )


@pytest.mark.parametrize(
    ("markdown_text", "expected"),
    [
        ("| Step | Notes |\n|---|---|\n| 1 | a<br>b |", "<td><p>a<br/>b</p></td>"),
        ("line one<br>line two", "<p>line one<br/>line two</p>"),
        ("a<BR>b", "a<br/>b"),
        ("a<br >b", "a<br/>b"),
        ("a<wbr>b", "a<wbr/>b"),
        ("a\n\n<hr>\n\nb", "<hr/>"),
    ],
)
def test_markdown_to_confluence_storage_self_closes_raw_void_tags(
    preprocessor_with_confluence: ConfluencePreprocessor,
    caplog: pytest.LogCaptureFixture,
    markdown_text: str,
    expected: str,
) -> None:
    """Raw HTML void tags (``<br>``) must not push conversion onto the fallback.

    The fallback wraps unparsed HTML in ``<p>``, which leaves the unclosed tag
    in the page and nests block elements in a paragraph.
    """
    result = preprocessor_with_confluence.markdown_to_confluence_storage(markdown_text)

    assert "Error converting markdown" not in caplog.text
    assert expected in result
    assert not result.startswith("<p><p>")
    assert "<p><table>" not in result


def test_markdown_to_confluence_storage_keeps_void_tag_text_in_code(
    preprocessor_with_confluence: ConfluencePreprocessor,
) -> None:
    result = preprocessor_with_confluence.markdown_to_confluence_storage(
        "Use `<br>` here\n\n```html\n<br>\n<img src=x>\n```"
    )

    assert "<code>&lt;br&gt;</code>" in result
    assert "<![CDATA[<br>\n<img src=x>" in result


@pytest.mark.parametrize(
    ("html_content", "expected"),
    [
        ('a<br title="x > y">b', 'a<br title="x > y"/>b'),
        ("a<br></br>b", "a<br/>b"),
        ("a<BR></BR>b", "a<br/>b"),
        ("<![CDATA[<BR>]]><br>", "<![CDATA[<BR>]]><br/>"),
        ("<!-- <br> --><br>", "<!-- <br> --><br/>"),
        ("<br><![CDATA[<br>", "<br/><![CDATA[<br>"),
        ("<brx> <b>x</b> <br/>", "<brx> <b>x</b> <br/>"),
        ("a<br class=gap>b", 'a<br class="gap"/>b'),
        (
            "<input disabled type=checkbox>",
            '<input disabled="disabled" type="checkbox"/>',
        ),
        ('<img alt=\'it"s\' src="a.png">', '<img alt=\'it"s\' src="a.png"/>'),
        ('<param name="q" value="x">', '<param name="q" value="x"/>'),
        ('<br title="A & B &amp; C &#38;">', '<br title="A &amp; B &amp; C &#38;"/>'),
        ('<img src="a.png?x=1&y=2">', '<img src="a.png?x=1&amp;y=2"/>'),
        ('<IMG SRC="photo.png">', '<img src="photo.png"/>'),
    ],
)
def test_self_close_void_tags(html_content: str, expected: str) -> None:
    from mcp_atlassian.preprocessing.confluence import _self_close_void_tags

    assert _self_close_void_tags(html_content) == expected


def test_markdown_to_confluence_storage_keeps_well_formed_void_pairs(
    preprocessor_with_confluence: ConfluencePreprocessor,
    caplog: pytest.LogCaptureFixture,
) -> None:
    result = preprocessor_with_confluence.markdown_to_confluence_storage("a<br></br>b")

    assert "Error converting markdown" not in caplog.text
    assert result == "<p>a<br/>b</p>"
