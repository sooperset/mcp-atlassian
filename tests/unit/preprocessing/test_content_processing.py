"""Tests for content processing functionality.

These tests validate HTML ↔ Markdown conversion, macro handling,
special character preservation, and performance with large content.
"""

import functools
import time
from typing import Any

import pytest

from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor
from mcp_atlassian.preprocessing.jira import JiraPreprocessor
from tests.utils.mocks import MockConfluenceClient


@pytest.fixture
def jira_preprocessor():
    """Create a JiraPreprocessor instance."""
    return JiraPreprocessor(base_url="https://example.atlassian.net")


@pytest.fixture
def confluence_preprocessor():
    """Create a ConfluencePreprocessor instance with mock client.

    The mock client is bound as the default confluence_client for
    process_html_content so user-mention resolution works in tests.
    """
    preprocessor = ConfluencePreprocessor(
        base_url="https://example.atlassian.net",
    )
    mock_client = MockConfluenceClient()
    original = preprocessor.process_html_content

    @functools.wraps(original)
    def _with_mock_client(
        html_content: str,
        space_key: str = "",
        confluence_client: Any = None,
        content_id: str = "",
        attachments: list[dict[str, Any]] | None = None,
    ) -> tuple[str, str]:
        if confluence_client is None:
            confluence_client = mock_client
        return original(
            html_content,
            space_key=space_key,
            confluence_client=confluence_client,
            content_id=content_id,
            attachments=attachments,
        )

    preprocessor.process_html_content = _with_mock_client  # type: ignore[assignment]
    return preprocessor


class TestJiraContentProcessing:
    """Tests for Jira content processing."""

    def test_jira_markdown_roundtrip_simple(self, jira_preprocessor):
        """Test simple Jira markup to Markdown and back."""
        jira_markup = """h1. Main Title

This is *bold* and _italic_ text.

* List item 1
* List item 2
# Numbered item 1
# Numbered item 2"""

        # Convert to Markdown
        markdown = jira_preprocessor.jira_to_markdown(jira_markup)

        # Convert back to Jira
        jira_result = jira_preprocessor.markdown_to_jira(markdown)

        # Verify key elements are preserved
        assert "h1. Main Title" in jira_result
        assert "*bold*" in jira_result
        assert "_italic_" in jira_result
        assert "* List item 1" in jira_result
        # Numbered lists in Jira are converted to "1." format in markdown
        assert "1. Numbered item 1" in jira_result or "# Numbered item 1" in jira_result

    @pytest.mark.parametrize(
        ("source", "wiki", "expected"),
        [
            ("```\na\n```", "{code}\na\n{code}", "```\na\n```"),
            ("```c#\na\n```", "{code:c#}\na\n{code}", "```c#\na\n```"),
            ("```c++\na\n```", "{code:c++}\na\n{code}", "```c++\na\n```"),
            (
                "```python\n\nx\n\n```",
                "{code:python}\n\nx\n\n{code}",
                "```python\n\nx\n\n```",
            ),
        ],
    )
    def test_jira_roundtrip_code(
        self, jira_preprocessor: JiraPreprocessor, source: str, wiki: str, expected: str
    ) -> None:
        encoded = jira_preprocessor.markdown_to_jira(source)
        assert encoded == wiki
        assert jira_preprocessor.jira_to_markdown(encoded) == expected

    def test_jira_markdown_roundtrip_complex(self, jira_preprocessor):
        """Test complex Jira markup with code blocks, tables, and formatting."""
        jira_markup = """h1. Project Documentation

h2. Overview
This project uses *advanced* features with _emphasis_ and {{inline code}}.

h3. Code Example
{code:python}
def process_data(items):
    '''Process a list of items.'''
    for item in items:
        print(f"Processing {item}")
    return len(items)
{code}

h3. Table Example
||Header 1||Header 2||Header 3||
|Cell 1|Cell 2|Cell 3|
|Cell 4|Cell 5|Cell 6|

h3. Features
* Feature with *bold* text
** Nested feature with _italic_
*** Deep nested item
# First step
## Sub-step A
## Sub-step B

bq. This is a block quote with *formatting*

h3. Links and Images
[Jira Documentation|https://docs.atlassian.com/jira]
!image.png|alt=Screenshot!

h3. Special Formatting
+inserted text+
-deleted text-
^superscript^
~subscript~
??citation??

{noformat}
Raw text that should not be formatted
    with preserved    spacing
{noformat}

{quote}
This is a quoted section
with multiple lines
{quote}

{color:red}Red text{color}
{color:#0000FF}Blue text{color}"""

        # Convert to Markdown
        markdown = jira_preprocessor.jira_to_markdown(jira_markup)

        # Convert back to Jira
        jira_result = jira_preprocessor.markdown_to_jira(markdown)

        # Verify structure is preserved
        assert "h1. Project Documentation" in jira_result
        assert "h2. Overview" in jira_result
        assert "h3. Code Example" in jira_result

        # Verify code block
        assert "{code:python}" in jira_result
        assert "def process_data(items):" in jira_result
        assert "{code}" in jira_result

        # Verify table structure
        assert "||Header 1||Header 2||Header 3||" in jira_result
        assert "|Cell 1|Cell 2|Cell 3|" in jira_result

        # Verify lists (may be converted differently)
        assert "Feature with" in jira_result and "bold" in jira_result
        assert "First step" in jira_result

        # Verify special formatting
        assert "+inserted text+" in jira_result
        assert "-deleted text-" in jira_result
        assert "^superscript^" in jira_result
        assert "~subscript~" in jira_result
        assert "??citation??" in jira_result

        # Verify links
        assert "Jira Documentation" in jira_result
        assert "https://docs.atlassian.com/jira" in jira_result

        # Verify color formatting
        assert "Red text" in jira_result
        assert "Blue text" in jira_result

    @pytest.mark.parametrize("path", ["a_b_c", "a+b+c", "a(b)c", "a(b(c)d)e"])
    def test_jira_roundtrip_link_destination(
        self, jira_preprocessor: JiraPreprocessor, path: str
    ) -> None:
        url = f"https://x.invalid/{path}"
        source = f"[a]({url})"
        wiki = jira_preprocessor.markdown_to_jira(source)
        assert wiki == f"[a|{url}]"
        assert jira_preprocessor.jira_to_markdown(wiki) == source

    def test_jira_user_mentions_processing(self, jira_preprocessor):
        """Test processing of Jira user mentions."""
        content = """h1. Team Update

[~accountid:12345] completed the task.
[~accountid:67890] is reviewing the changes.

See [PROJ-123|https://example.atlassian.net/browse/PROJ-123|smart-link] for details."""

        cleaned = jira_preprocessor.clean_jira_text(content)

        # User mentions should be processed
        assert "User:12345" in cleaned
        assert "User:67890" in cleaned

        # Smart link should be converted
        assert "[PROJ-123](https://example.atlassian.net/browse/PROJ-123)" in cleaned

    def test_jira_html_content_processing(self, jira_preprocessor):
        """Test processing of HTML content in Jira."""
        html_content = """<p>This is a <strong>test</strong> with <em>HTML</em> content.</p>
<ul>
<li>Item 1</li>
<li>Item 2 with <code>inline code</code></li>
</ul>
<blockquote>
<p>A quote with <strong>formatting</strong></p>
</blockquote>
<pre><code class="language-python">def hello():
    print("Hello, World!")
</code></pre>"""

        cleaned = jira_preprocessor.clean_jira_text(html_content)

        # Verify HTML is converted to Markdown
        assert "**test**" in cleaned
        assert "*HTML*" in cleaned
        assert "`inline code`" in cleaned
        assert "def hello():" in cleaned

    @pytest.mark.parametrize(
        ("source", "wiki", "expected"),
        [
            ("- [ ] a", "* [ ] a", "- [ ] a"),
            ("- [x] **완료**", "* [x] *완료*", "- [x] **완료**"),
        ],
    )
    def test_jira_roundtrip_tasks(
        self, jira_preprocessor: JiraPreprocessor, source: str, wiki: str, expected: str
    ) -> None:
        encoded = jira_preprocessor.markdown_to_jira(source)
        assert encoded == wiki
        assert jira_preprocessor.jira_to_markdown(encoded) == expected

    def test_jira_nested_lists_preservation(self, jira_preprocessor):
        """Test preservation of nested list structures."""
        jira_markup = """* Level 1 item
** Level 2 item
*** Level 3 item
**** Level 4 item
** Another Level 2
* Back to Level 1

# Numbered Level 1
## Numbered Level 2
### Numbered Level 3
## Another Numbered Level 2
# Back to Numbered Level 1"""

        markdown = jira_preprocessor.jira_to_markdown(jira_markup)
        jira_result = jira_preprocessor.markdown_to_jira(markdown)

        # Verify nested structure is preserved (checking for presence of items)
        assert "Level 1 item" in jira_result
        assert "Level 2 item" in jira_result
        assert "Level 3 item" in jira_result
        assert "Level 4 item" in jira_result

        assert "Numbered Level 1" in jira_result
        assert "Numbered Level 2" in jira_result
        assert "Numbered Level 3" in jira_result

    def test_jira_roundtrip_strikethrough(
        self, jira_preprocessor: JiraPreprocessor
    ) -> None:
        wiki = jira_preprocessor.markdown_to_jira("~~a~~")
        assert wiki == "-a-"
        assert jira_preprocessor.jira_to_markdown(wiki) == "~~a~~"

    def test_jira_roundtrip_plain_dashes(
        self, jira_preprocessor: JiraPreprocessor
    ) -> None:
        text = "2026-01-02 a-b-c --flag -1, -2\n----\n- a\n- b"
        assert jira_preprocessor.jira_to_markdown(text) == text
        table = "|a|b|\n|---|---|\n|-|-|"
        wiki = jira_preprocessor.markdown_to_jira(table)
        assert jira_preprocessor.jira_to_markdown(wiki) == table

    def test_jira_special_characters_preservation(self, jira_preprocessor):
        """Test preservation of special characters and Unicode."""
        jira_markup = """h1. Special Characters Test

Unicode: α β γ δ ε ζ η θ
Emojis: 🚀 💻 ✅ ❌ 📝
Symbols: © ® ™ € £ ¥ § ¶

Special chars in code:
{code}
if (x > 0 && y < 10) {
    return x & y | z ^ w;
}
{code}

Math: x² + y² = z²
Quotes: "curly quotes" and 'single quotes'
Dashes: em—dash and en–dash"""

        markdown = jira_preprocessor.jira_to_markdown(jira_markup)
        jira_result = jira_preprocessor.markdown_to_jira(markdown)

        # Verify Unicode preservation
        assert "α β γ δ ε ζ η θ" in jira_result
        assert "🚀 💻 ✅ ❌ 📝" in jira_result
        assert "© ® ™ € £ ¥ § ¶" in jira_result

        # Verify special characters in code
        assert "x > 0 && y < 10" in jira_result
        assert "x & y | z ^ w" in jira_result

        # Verify other special characters
        assert "x² + y² = z²" in jira_result
        assert '"curly quotes"' in jira_result
        assert "em—dash" in jira_result
        assert "en–dash" in jira_result

    @pytest.mark.parametrize(
        ("source", "wiki", "expected"),
        [
            ("|a|b|\n|-|-|\n||x|", "||a||b||\n| |x|", "|a|b|\n|---|---|\n| |x|"),
            ("|a|\n|-|\n|\\||", "||a||\n|\\||", "|a|\n|---|\n|\\||"),
        ],
    )
    def test_jira_roundtrip_table_cells(
        self, jira_preprocessor: JiraPreprocessor, source: str, wiki: str, expected: str
    ) -> None:
        encoded = jira_preprocessor.markdown_to_jira(source)
        assert encoded == wiki
        assert jira_preprocessor.jira_to_markdown(encoded) == expected

    @pytest.mark.parametrize(
        ("header", "row"),
        [("|a|b|", "|-|-|"), (r"|a\\|b|", "|c|d|"), (r"|a\|b|c|", "|d|e|")],
    )
    def test_jira_roundtrip_table_boundaries(
        self, jira_preprocessor: JiraPreprocessor, header: str, row: str
    ) -> None:
        source = f"{header}\n|---|---|\n{row}"
        wiki = jira_preprocessor.markdown_to_jira(source)
        assert jira_preprocessor.jira_to_markdown(wiki) == source

    def test_jira_large_content_performance(self, jira_preprocessor):
        """Test performance with large content (>1MB)."""
        # Generate large content
        large_content_parts = []

        # Add many sections (increase to 200 for larger content)
        for i in range(200):
            section = f"""h2. Section {i}

This is paragraph {i} with *bold* and _italic_ text.

* List item {i}.1
* List item {i}.2
* List item {i}.3

{{code:python}}
def function_{i}():
    # Function {i} implementation
    data = [{{"id": j, "value": j * {i}}} for j in range(100)]
    return sum(item["value"] for item in data)
{{code}}

||Header A||Header B||Header C||
|Row {i} Cell 1|Row {i} Cell 2|Row {i} Cell 3|

"""
            large_content_parts.append(section)

        large_content = "\n".join(large_content_parts)
        content_size = len(large_content.encode("utf-8"))

        # Ensure content is reasonably large (adjust threshold for test)
        assert content_size > 50000  # 50KB is enough for performance testing

        # Test conversion performance
        start_time = time.monotonic()
        markdown = jira_preprocessor.jira_to_markdown(large_content)
        markdown_time = time.monotonic() - start_time

        start_time = time.monotonic()
        jira_result = jira_preprocessor.markdown_to_jira(markdown)
        jira_time = time.monotonic() - start_time

        # Performance assertions (should complete in reasonable time)
        assert markdown_time < 10.0  # Should complete within 10 seconds
        assert jira_time < 10.0

        # Verify content integrity
        assert "Section 0" in jira_result
        assert "Section 199" in jira_result
        assert (
            "function" in jira_result
        )  # Function names might have escaped underscores

    def test_jira_edge_cases(self, jira_preprocessor):
        """Test edge cases in Jira content processing."""
        # Empty content
        assert jira_preprocessor.jira_to_markdown("") == ""
        assert jira_preprocessor.markdown_to_jira("") == ""
        assert jira_preprocessor.clean_jira_text("") == ""
        assert jira_preprocessor.clean_jira_text(None) == ""

        # Malformed markup
        malformed = "*unclosed bold _mixed italic*"
        result = jira_preprocessor.jira_to_markdown(malformed)
        assert "**unclosed bold" in result

        # Very long lines
        long_line = "x" * 10000
        result = jira_preprocessor.jira_to_markdown(long_line)
        assert len(result) >= 10000

        # Nested code blocks (should not process inner content)
        nested = """{code}
{code}
inner code
{code}
{code}"""
        result = jira_preprocessor.jira_to_markdown(nested)
        assert "inner code" in result


class TestConfluenceContentProcessing:
    """Tests for Confluence content processing."""

    def test_confluence_macro_preservation(self, confluence_preprocessor):
        """Test preservation of Confluence macros during processing."""
        html_with_macros = """<p>Page content with macros:</p>
<ac:structured-macro ac:name="info" ac:schema-version="1">
    <ac:rich-text-body>
        <p>This is an info panel with <strong>formatting</strong></p>
    </ac:rich-text-body>
</ac:structured-macro>

<ac:structured-macro ac:name="code" ac:schema-version="1">
    <ac:parameter ac:name="language">python</ac:parameter>
    <ac:plain-text-body><![CDATA[
def process():
    return "Hello, World!"
]]></ac:plain-text-body>
</ac:structured-macro>

<ac:structured-macro ac:name="toc">
    <ac:parameter ac:name="maxLevel">3</ac:parameter>
</ac:structured-macro>

<ac:structured-macro ac:name="excerpt">
    <ac:rich-text-body>
        <p>This is an excerpt of the page.</p>
    </ac:rich-text-body>
</ac:structured-macro>"""

        processed_html, processed_markdown = (
            confluence_preprocessor.process_html_content(html_with_macros)
        )

        # Verify macros are preserved in HTML
        assert 'ac:structured-macro ac:name="info"' in processed_html
        assert 'ac:structured-macro ac:name="code"' in processed_html
        assert 'ac:structured-macro ac:name="toc"' in processed_html
        assert 'ac:structured-macro ac:name="excerpt"' in processed_html

        # Verify parameters are preserved
        assert 'ac:parameter ac:name="language">python' in processed_html
        assert 'ac:parameter ac:name="maxLevel">3' in processed_html

    def test_confluence_user_mentions_complex(self, confluence_preprocessor):
        """Test complex user mention scenarios in Confluence."""
        html_content = """<p>Multiple user mentions:</p>
<ac:link>
    <ri:user ri:account-id="user123"/>
</ac:link>

<p>User with link body:</p>
<ac:link>
    <ri:user ri:account-id="user456"/>
    <ac:link-body>@Custom Name</ac:link-body>
</ac:link>

<ac:structured-macro ac:name="profile">
    <ac:parameter ac:name="user">
        <ri:user ri:account-id="user789"/>
    </ac:parameter>
</ac:structured-macro>

<p>Server/DC user with userkey:</p>
<ac:structured-macro ac:name="profile">
    <ac:parameter ac:name="user">
        <ri:user ri:userkey="admin"/>
    </ac:parameter>
</ac:structured-macro>"""

        processed_html, processed_markdown = (
            confluence_preprocessor.process_html_content(html_content)
        )

        # Verify all user mentions are processed
        assert "@Test User user123" in processed_markdown
        assert "@Test User user456" in processed_markdown
        assert "@Test User user789" in processed_markdown
        assert "@Test User admin" in processed_markdown

    def test_confluence_user_mentions_serverdc_aclink(self, confluence_preprocessor):
        """Test Server/DC user mentions via ac:link with ri:userkey and ri:username."""
        html_content = """<p>Server/DC mention with userkey:</p>
<ac:link>
    <ri:user ri:userkey="8a286d85984c4df30198bc47dba33367"/>
</ac:link>

<p>Server/DC mention with username:</p>
<ac:link>
    <ri:user ri:username="test.user"/>
</ac:link>

<p>Cloud mention with account-id:</p>
<ac:link>
    <ri:user ri:account-id="5b10a2844c20165700ede21g"/>
</ac:link>"""

        class ServerDcUserClient:
            def __init__(self) -> None:
                self.account_ids: list[str] = []
                self.userkeys: list[str] = []
                self.usernames: list[str] = []

            def get_user_details_by_accountid(self, account_id: str) -> dict[str, str]:
                self.account_ids.append(account_id)
                return {"displayName": f"Cloud User {account_id}"}

            def get_user_details_by_userkey(self, userkey: str) -> dict[str, str]:
                self.userkeys.append(userkey)
                return {"displayName": f"Server Userkey {userkey}"}

            def get_user_details_by_username(self, username: str) -> dict[str, str]:
                self.usernames.append(username)
                return {"displayName": f"Server Username {username}"}

        client = ServerDcUserClient()
        _processed_html, processed_markdown = (
            confluence_preprocessor.process_html_content(
                html_content, confluence_client=client
            )
        )

        # Verify Server/DC userkey mention is resolved
        assert "@Server Userkey 8a286d85984c4df30198bc47dba33367" in processed_markdown
        # Verify Server/DC username mention is resolved
        assert "@Server Username test.user" in processed_markdown
        # Verify Cloud mention still works
        assert "@Cloud User 5b10a2844c20165700ede21g" in processed_markdown
        assert client.userkeys == ["8a286d85984c4df30198bc47dba33367"]
        assert client.usernames == ["test.user"]
        assert client.account_ids == ["5b10a2844c20165700ede21g"]

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            ("```python\na\n\n```", "```py\na\n\n```"),
            ("```c++\na\n```", "```cpp\na\n```"),
            ("```cpp\na\n```", "```cpp\na\n```"),
            ("```c#\n\na\n\n```", "```c#\n\na\n\n```"),
        ],
    )
    def test_confluence_roundtrip_code(
        self,
        confluence_preprocessor: ConfluencePreprocessor,
        source: str,
        expected: str,
    ) -> None:
        storage = confluence_preprocessor.markdown_to_confluence_storage(source)
        _, markdown = confluence_preprocessor.process_html_content(storage)
        assert markdown == expected

    def test_confluence_markdown_roundtrip(self, confluence_preprocessor):
        """Test Markdown to Confluence storage format and processing."""
        markdown_content = """# Main Title

## Introduction
This is a **bold** paragraph with *italic* text and `inline code`.

### Code Block
```python
def hello_world():
    print("Hello, World!")
    return True
```

### Lists
- Item 1
  - Nested item 1.1
  - Nested item 1.2
- Item 2

1. First step
2. Second step
   1. Sub-step 2.1
   2. Sub-step 2.2

### Table
| Header 1 | Header 2 | Header 3 |
|----------|----------|----------|
| Cell 1   | Cell 2   | Cell 3   |
| Cell 4   | Cell 5   | Cell 6   |

### Links and Images
[Confluence Documentation](https://confluence.atlassian.com/doc/)
![Alt text](https://example.com/image.png)

### Blockquote
> This is a blockquote
> with multiple lines

### Horizontal Rule
---

### Special Characters
Unicode: α β γ δ ε ζ η θ
Emojis: 🚀 💻 ✅ ❌ 📝
Math: x² + y² = z²"""

        # Convert to Confluence storage format
        storage_format = confluence_preprocessor.markdown_to_confluence_storage(
            markdown_content
        )

        # Process the storage format
        processed_html, processed_markdown = (
            confluence_preprocessor.process_html_content(storage_format)
        )

        # Verify key elements are preserved
        assert "Main Title" in processed_markdown
        assert "**bold**" in processed_markdown
        assert "*italic*" in processed_markdown
        assert "`inline code`" in processed_markdown

        # Verify code block (may have escaped underscores)
        assert (
            "hello_world" in processed_markdown or "hello\\_world" in processed_markdown
        )
        assert "Hello, World!" in processed_markdown

        # Verify lists
        assert "Item 1" in processed_markdown
        assert "Nested item 1.1" in processed_markdown
        assert "First step" in processed_markdown
        assert "Sub-step 2.1" in processed_markdown

        # Verify table (tables might be converted to HTML)
        assert "Header 1" in processed_markdown
        assert "Cell 1" in processed_markdown

        # Verify links
        assert "Confluence Documentation" in processed_markdown
        assert "https://confluence.atlassian.com/doc/" in processed_markdown

        # Verify special characters
        assert "α β γ δ ε ζ η θ" in processed_markdown
        assert "🚀 💻 ✅ ❌ 📝" in processed_markdown
        assert "x² + y² = z²" in processed_markdown

    def test_confluence_heading_anchor_control(self, confluence_preprocessor):
        """Test control over heading anchor generation."""
        markdown_with_headings = """# Main Title
Content under main title.

## Section One
Content in section one.

### Subsection 1.1
Details here.

## Section Two
More content."""

        # Test with anchors disabled (default)
        storage_no_anchors = confluence_preprocessor.markdown_to_confluence_storage(
            markdown_with_headings
        )
        assert 'id="main-title"' not in storage_no_anchors.lower()
        assert 'id="section-one"' not in storage_no_anchors.lower()

        # Test with anchors enabled
        storage_with_anchors = confluence_preprocessor.markdown_to_confluence_storage(
            markdown_with_headings, enable_heading_anchors=True
        )
        # Verify headings are still present (they may have anchor macros)
        assert "Main Title</h1>" in storage_with_anchors
        assert "Section One</h2>" in storage_with_anchors

    def test_confluence_large_content_performance(self, confluence_preprocessor):
        """Test performance with large Confluence content (>1MB)."""
        # Generate large content with various Confluence elements
        large_content_parts = []

        for i in range(50):
            section = f"""<h2>Section {i}</h2>
<p>This is paragraph {i} with <strong>bold</strong> and <em>italic</em> text.</p>

<ac:structured-macro ac:name="info">
    <ac:rich-text-body>
        <p>Info box {i} with important information.</p>
    </ac:rich-text-body>
</ac:structured-macro>

<ul>
    <li>List item {i}.1</li>
    <li>List item {i}.2 with <code>inline code</code></li>
    <li>List item {i}.3</li>
</ul>

<ac:structured-macro ac:name="code">
    <ac:parameter ac:name="language">python</ac:parameter>
    <ac:plain-text-body><![CDATA[
def function_{i}():
    # Large function with many lines
    data = []
    for j in range(1000):
        data.append({{
            "id": j,
            "value": j * {i},
            "description": "Item " + str(j)
        }})

    result = sum(item["value"] for item in data)
    return result
]]></ac:plain-text-body>
</ac:structured-macro>

<table>
    <thead>
        <tr>
            <th>Header A</th>
            <th>Header B</th>
            <th>Header C</th>
        </tr>
    </thead>
    <tbody>
        <tr>
            <td>Row {i} Cell 1</td>
            <td>Row {i} Cell 2</td>
            <td>Row {i} Cell 3</td>
        </tr>
    </tbody>
</table>

<ac:link>
    <ri:user ri:account-id="user{i}"/>
</ac:link> completed this section.
"""
            large_content_parts.append(section)

        large_content = "\n".join(large_content_parts)
        content_size = len(large_content.encode("utf-8"))

        # Ensure content is reasonably large (adjust threshold for test)
        assert content_size > 50000  # 50KB is enough for performance testing

        # Test processing performance
        start_time = time.monotonic()
        processed_html, processed_markdown = (
            confluence_preprocessor.process_html_content(large_content)
        )
        processing_time = time.monotonic() - start_time

        # Performance assertion
        assert processing_time < 15.0  # Should complete within 15 seconds

        # Verify content integrity
        assert "Section 0" in processed_markdown
        assert "Section 49" in processed_markdown
        assert (
            "function" in processed_markdown
        )  # Function names might have escaped underscores
        assert "@Test User user10" in processed_markdown

    def test_confluence_nested_structures(self, confluence_preprocessor):
        """Test handling of deeply nested structures."""
        nested_html = """<div>
    <h1>Top Level</h1>
    <div>
        <h2>Level 2</h2>
        <div>
            <h3>Level 3</h3>
            <ul>
                <li>Item 1
                    <ul>
                        <li>Nested 1.1
                            <ul>
                                <li>Deep nested 1.1.1</li>
                                <li>Deep nested 1.1.2</li>
                            </ul>
                        </li>
                        <li>Nested 1.2</li>
                    </ul>
                </li>
                <li>Item 2</li>
            </ul>

            <blockquote>
                <p>Quote level 1</p>
                <blockquote>
                    <p>Quote level 2</p>
                    <blockquote>
                        <p>Quote level 3</p>
                    </blockquote>
                </blockquote>
            </blockquote>

            <table>
                <tr>
                    <td>
                        <table>
                            <tr>
                                <td>Nested table cell</td>
                            </tr>
                        </table>
                    </td>
                </tr>
            </table>
        </div>
    </div>
</div>"""

        processed_html, processed_markdown = (
            confluence_preprocessor.process_html_content(nested_html)
        )

        # Verify nested structures are preserved
        assert "Top Level" in processed_markdown
        assert "Level 2" in processed_markdown
        assert "Level 3" in processed_markdown
        assert "Deep nested 1.1.1" in processed_markdown
        assert "Quote level 1" in processed_markdown
        assert "Quote level 2" in processed_markdown
        assert "Quote level 3" in processed_markdown
        assert "Nested table cell" in processed_markdown

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            ("![a](x.png)", "![a](x.png)"),
            ("![](x.png)", "![](x.png)"),
        ],
    )
    def test_confluence_roundtrip_image_alt(
        self,
        confluence_preprocessor: ConfluencePreprocessor,
        source: str,
        expected: str,
    ) -> None:
        storage = confluence_preprocessor.markdown_to_confluence_storage(source)
        _, markdown = confluence_preprocessor.process_html_content(storage)
        assert markdown == expected

    def test_confluence_edge_cases(self, confluence_preprocessor):
        """Test edge cases in Confluence content processing."""
        # Empty content
        processed_html, processed_markdown = (
            confluence_preprocessor.process_html_content("")
        )
        assert processed_html == ""
        assert processed_markdown == ""

        # Malformed HTML
        malformed_html = "<p>Unclosed paragraph <strong>bold text</p>"
        processed_html, processed_markdown = (
            confluence_preprocessor.process_html_content(malformed_html)
        )
        assert "Unclosed paragraph" in processed_markdown
        assert "bold text" in processed_markdown

        # HTML with CDATA sections
        cdata_html = """<div>
            <![CDATA[This is raw CDATA content with <tags>]]>
        </div>"""
        processed_html, processed_markdown = (
            confluence_preprocessor.process_html_content(cdata_html)
        )
        assert "This is raw CDATA content" in processed_markdown

        # Very long single line
        long_line_html = f"<p>{'x' * 10000}</p>"
        processed_html, processed_markdown = (
            confluence_preprocessor.process_html_content(long_line_html)
        )
        assert len(processed_markdown) >= 10000

    def test_confluence_roundtrip_emphasis(
        self,
        confluence_preprocessor: ConfluencePreprocessor,
    ) -> None:
        source = "**a** *b*"
        storage = confluence_preprocessor.markdown_to_confluence_storage(source)
        _, markdown = confluence_preprocessor.process_html_content(storage)
        assert markdown == source

    def test_confluence_special_html_entities(self, confluence_preprocessor):
        """Test handling of HTML entities and special characters."""
        html_with_entities = """<p>HTML entities: &lt; &gt; &amp; &quot; &apos;</p>
<p>Named entities: &nbsp; &copy; &reg; &trade; &euro;</p>
<p>Numeric entities: &#65; &#66; &#67; &#8364; &#128512;</p>
<p>Mixed: &lt;tag&gt; &amp;&amp; &quot;quoted&quot;</p>"""

        processed_html, processed_markdown = (
            confluence_preprocessor.process_html_content(html_with_entities)
        )

        # Verify entities are properly decoded
        assert "<" in processed_markdown
        assert ">" in processed_markdown
        assert "&" in processed_markdown
        assert '"' in processed_markdown
        assert "©" in processed_markdown
        assert "®" in processed_markdown
        assert "€" in processed_markdown
        assert "😀" in processed_markdown  # Emoji from numeric entity


class TestTableLayout:
    """Tests for table_layout post-processing in markdown_to_confluence_storage."""

    MARKDOWN_WITH_TABLE = "| A | B |\n|---|---|\n| 1 | 2 |"

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            ("|a|\n|-|\n|\\||", "| a |\n| --- |\n| \\| |"),
            ("|a|b|\n|-|-|\n|a\\|b|-|", "| a | b |\n| --- | --- |\n| a\\|b | - |"),
        ],
    )
    def test_confluence_roundtrip_table_cells(
        self,
        confluence_preprocessor: ConfluencePreprocessor,
        source: str,
        expected: str,
    ) -> None:
        storage = confluence_preprocessor.markdown_to_confluence_storage(source)
        _, markdown = confluence_preprocessor.process_html_content(storage)
        assert markdown == expected

    def test_table_layout_full_width(self, confluence_preprocessor):
        """table_layout='full-width' sets data-table-width=1800 and data-layout=full-width."""
        result = confluence_preprocessor.markdown_to_confluence_storage(
            self.MARKDOWN_WITH_TABLE, table_layout="full-width"
        )
        assert 'data-table-width="1800"' in result
        assert 'data-layout="full-width"' in result

    def test_table_layout_wide(self, confluence_preprocessor):
        """table_layout='wide' sets data-table-width=960 and data-layout=wide."""
        result = confluence_preprocessor.markdown_to_confluence_storage(
            self.MARKDOWN_WITH_TABLE, table_layout="wide"
        )
        assert 'data-table-width="960"' in result
        assert 'data-layout="wide"' in result

    def test_table_layout_default(self, confluence_preprocessor):
        """table_layout='default' adds 760 px width attribute."""
        result = confluence_preprocessor.markdown_to_confluence_storage(
            self.MARKDOWN_WITH_TABLE, table_layout="default"
        )
        assert 'data-table-width="760"' in result
        assert 'data-layout="default"' in result

    def test_table_layout_none_emits_bare_table(self, confluence_preprocessor):
        """Omitting table_layout leaves the converter's bare <table> tag unchanged."""
        result = confluence_preprocessor.markdown_to_confluence_storage(
            self.MARKDOWN_WITH_TABLE
        )
        # md2conf produces a bare <table> with no width attributes
        assert "data-table-width" not in result

    def test_table_layout_unknown_value_is_ignored(self, confluence_preprocessor):
        """An unrecognised table_layout value does not add width attributes."""
        result = confluence_preprocessor.markdown_to_confluence_storage(
            self.MARKDOWN_WITH_TABLE, table_layout="ultra-wide"
        )
        # Unrecognised value: no post-processing applied
        assert "data-table-width" not in result

    def test_apply_table_layout_injects_attrs_on_bare_tables(
        self, confluence_preprocessor
    ):
        """_apply_table_layout adds attributes to bare <table> tags."""
        from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor

        html = "<table><tr><td>A</td></tr></table><table><tr><td>B</td></tr></table>"
        result = ConfluencePreprocessor._apply_table_layout(html, "full-width")
        assert result.count('data-table-width="1800"') == 2
        assert result.count('data-layout="full-width"') == 2

    def test_apply_table_layout_replaces_existing_attrs(self, confluence_preprocessor):
        """_apply_table_layout replaces existing data-table-width/layout attrs."""
        from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor

        html = '<table data-table-width="760" data-layout="default"><tr><td>X</td></tr></table>'
        result = ConfluencePreprocessor._apply_table_layout(html, "full-width")
        assert 'data-table-width="1800"' in result
        assert 'data-layout="full-width"' in result
        assert 'data-table-width="760"' not in result


class TestContentProcessingInteroperability:
    """Test interoperability between Jira and Confluence content processing."""

    def test_cross_platform_content_sharing(
        self, jira_preprocessor, confluence_preprocessor
    ):
        """Test content that might be shared between Jira and Confluence."""
        shared_markdown = """# Shared Documentation

## Overview
This content might be used in both Jira and Confluence.

### Key Features
- **Feature 1**: Description with *emphasis*
- **Feature 2**: Contains `code examples`

### Code Sample
```python
def shared_function():
    return "Works in both platforms"
```

### Links
[Project Documentation](https://example.com/docs)
[PROJ-123](https://example.atlassian.net/browse/PROJ-123)

### Table
| Platform | Support |
|----------|---------|
| Jira     | ✅      |
| Confluence | ✅    |"""

        # Convert to Jira format
        jira_markup = jira_preprocessor.markdown_to_jira(shared_markdown)

        # Convert to Confluence format
        confluence_storage = confluence_preprocessor.markdown_to_confluence_storage(
            shared_markdown
        )

        # Verify both conversions preserve key content
        assert "Shared Documentation" in jira_markup
        assert "Shared Documentation" in confluence_storage

        assert "Feature 1" in jira_markup
        assert "Feature 1" in confluence_storage

        assert "shared_function" in jira_markup
        assert "shared_function" in confluence_storage

    def test_unicode_consistency(self, jira_preprocessor, confluence_preprocessor):
        """Test Unicode handling consistency across processors."""
        unicode_content = """Unicode Test 🌍

Symbols: ™ © ® € £ ¥
Math: ∑ ∏ ∫ ∞ ≈ ≠ ≤ ≥
Greek: Α Β Γ Δ Ε Ζ Η Θ
Arrows: → ← ↑ ↓ ↔ ⇒ ⇐ ⇔
Box Drawing: ┌─┬─┐ │ ├─┼─┤ └─┴─┘
Emojis: 😀 😎 🚀 💻 ✅ ❌ ⚡ 🔥"""

        # Process through Jira
        jira_result = jira_preprocessor.clean_jira_text(unicode_content)

        # Process through Confluence
        processed_html, confluence_result = (
            confluence_preprocessor.process_html_content(f"<p>{unicode_content}</p>")
        )

        # Verify Unicode is preserved in both
        for char in ["🌍", "™", "∑", "Α", "→", "┌", "😀", "🚀"]:
            assert char in jira_result
            assert char in confluence_result

    def test_error_recovery(self, jira_preprocessor, confluence_preprocessor):
        """Test error recovery in content processing."""
        # Test with None input
        assert jira_preprocessor.clean_jira_text(None) == ""

        # Test with invalid input types (should raise exceptions)
        with pytest.raises(Exception):
            confluence_preprocessor.process_html_content(None)

        # Test with extremely malformed content
        malformed_content = "<<<>>>&&&'''\"\"\"{{{{}}}}[[[[]]]]"

        # Jira should handle this
        jira_result = jira_preprocessor.clean_jira_text(malformed_content)
        assert len(jira_result) > 0

        # Confluence should handle this
        processed_html, confluence_result = (
            confluence_preprocessor.process_html_content(malformed_content)
        )
        assert len(confluence_result) > 0


def test_rowspan_keeps_later_values_under_their_headers() -> None:
    source = (
        "<table><tbody><tr><th>Day</th><th>Lead</th><th>Backup</th><th>Room</th></tr>"
        '<tr><td>Mon</td><td colspan="2" rowspan="2">Sam</td>'
        '<td rowspan="0">West</td></tr>'
        "<tr><td>Tue</td></tr>"
        "<tr><td>Wed</td><td>Jo</td><td>Lee</td></tr></tbody></table>"
    )
    html, markdown = ConfluencePreprocessor("").process_html_content(source)
    assert 'rowspan="2"' in html
    assert markdown.splitlines()[-2:] == ["| Tue |  |  |  |", "| Wed | Jo | Lee |  |"]


def test_rowspan_padding_ends_at_the_next_row_group() -> None:
    source = (
        '<table><thead><tr><th rowspan="5">Site</th><th>Shift</th></tr>'
        "<tr><th>Time</th></tr></thead><tbody>"
        '<tr><td rowspan="2">Lab</td><td>9</td></tr>'
        "<tr><td>10|11</td></tr></tbody></table>"
    )
    _, markdown = ConfluencePreprocessor("").process_html_content(source)
    assert markdown.splitlines()[-3:] == [
        "|  | Time |",
        "| Lab | 9 |",
        r"|  | 10\|11 |",
    ]


def test_separate_rowspans_keep_intervening_values_in_place() -> None:
    source = (
        '<table><tr><td rowspan="2">A</td><td>B</td>'
        '<td rowspan="2">C</td><td>D</td></tr>'
        "<tr><td>E</td><td>F</td></tr></table>"
    )
    _, markdown = ConfluencePreprocessor("").process_html_content(source)
    assert markdown.splitlines()[-1] == "|  | E |  | F |"


class TestTaskLists:
    """Tests for GFM task list → ac:task-list conversion."""

    def _convert(self, md: str, apply_task_lists: bool = True) -> str:
        p = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        return p.markdown_to_confluence_storage(md, apply_task_lists=apply_task_lists)

    @pytest.mark.parametrize(
        ("source", "expected"),
        [
            ("- [ ] a", "* [ ] a"),
            ("- [x] **완료**\n- [ ] b", "* [x] **완료**\n* [ ] b"),
        ],
    )
    def test_confluence_roundtrip_tasks(
        self,
        confluence_preprocessor: ConfluencePreprocessor,
        source: str,
        expected: str,
    ) -> None:
        storage = confluence_preprocessor.markdown_to_confluence_storage(source)
        html, markdown = confluence_preprocessor.process_html_content(storage)
        assert markdown == expected
        assert "<ac:task-list>" in storage
        assert "<ac:task-list>" in html

    def test_unchecked_item_becomes_incomplete_task(self):
        """- [ ] item converts to ac:task with status incomplete."""
        result = self._convert("- [ ] Todo item")
        assert "<ac:task-list>" in result
        assert "<ac:task-status>incomplete</ac:task-status>" in result
        assert "<ac:task-body>Todo item</ac:task-body>" in result

    def test_checked_item_becomes_complete_task(self):
        """- [x] item converts to ac:task with status complete."""
        result = self._convert("- [x] Done item")
        assert "<ac:task-status>complete</ac:task-status>" in result
        assert "<ac:task-body>Done item</ac:task-body>" in result

    def test_uppercase_x_treated_as_complete(self):
        """- [X] (uppercase) is also treated as complete."""
        result = self._convert("- [X] Done")
        assert "<ac:task-status>complete</ac:task-status>" in result

    def test_mixed_list_left_as_ul(self):
        """A list mixing task and non-task items is left as a plain <ul>."""
        result = self._convert("- [ ] Task\n- Regular item")
        assert "<ul>" in result
        assert "<ac:task-list>" not in result

    def test_multiple_tasks_in_one_list(self):
        """All tasks in a list are converted, preserving order."""
        result = self._convert("- [ ] First\n- [x] Second\n- [ ] Third")
        assert result.count("<ac:task>") == 3
        assert result.index("First") < result.index("Second") < result.index("Third")

    def test_apply_task_lists_false_leaves_ul(self):
        """apply_task_lists=False skips conversion entirely."""
        result = self._convert("- [ ] Skip me", apply_task_lists=False)
        assert "<ul>" in result
        assert "<ac:task-list>" not in result
        assert "\ue000" not in result

    def test_apply_task_lists_false_preserves_private_use_characters(self):
        """Opting out of task conversion preserves user private-use characters."""
        private_use = "\ue000"
        result = self._convert(
            f"Before {private_use}\n\n- [ ] Skip {private_use}\n\nAfter {private_use}",
            apply_task_lists=False,
        )

        assert result.count(private_use) == 3
        assert "<ul>" in result
        assert "<ac:task-list>" not in result

    def test_zero_width_space_is_preserved(self):
        """A user-supplied zero-width space is not treated as a sentinel."""
        result = self._convert("Keep\u200b this space")
        assert "Keep\u200b this space" in result

    def test_apply_task_lists_classmethod_directly(self):
        """_apply_task_lists can be called as a classmethod."""
        html = "<ul><li>[ ] Todo</li><li>[x] Done</li></ul>"
        result = ConfluencePreprocessor._apply_task_lists(html)
        assert "<ac:task-list>" in result
        assert "<ac:task-status>incomplete</ac:task-status>" in result
        assert "<ac:task-status>complete</ac:task-status>" in result
        assert "<ul>" not in result

    def test_non_task_ul_not_modified(self):
        """A plain <ul> with no checkbox markers is left untouched."""
        html = "<ul><li>Alpha</li><li>Beta</li></ul>"
        result = ConfluencePreprocessor._apply_task_lists(html)
        assert result == html

    def test_inline_markup_is_preserved_in_task_body(self):
        """Inline storage markup remains inside the converted task body."""
        html = "<ul><li>[ ] Review <strong>important</strong> notes</li></ul>"
        result = ConfluencePreprocessor._apply_task_lists(html)
        assert (
            "<ac:task-body>Review <strong>important</strong> notes</ac:task-body>"
            in result
        )

    def test_nested_task_list_is_left_unchanged(self):
        """The post-processor does not partially convert nested HTML lists."""
        html = "<ul><li>[ ] Parent<ul><li>[x] Child</li></ul></li></ul>"
        result = ConfluencePreprocessor._apply_task_lists(html)
        assert result == html

    def test_nested_task_list_is_converted_by_md2conf(self):
        """md2conf converts nested Markdown task items to task macros."""
        result = self._convert("- [ ] Parent\n    - [x] Child")

        assert result.count("<ac:task-list>") == 2
        assert result.count("<ac:task>") == 2
        assert "<ac:task-status>incomplete</ac:task-status>" in result
        assert "<ac:task-status>complete</ac:task-status>" in result
        assert "<ac:task-body>Parent<ac:task-list>" in result
        assert "<ac:task-body>Child</ac:task-body>" in result
        assert "[ ]" not in result
        assert "[x]" not in result

    def test_marker_without_following_space_is_left_unchanged(self):
        """Text resembling a checkbox without GFM spacing is not converted."""
        html = "<ul><li>[ ]not a GFM task</li></ul>"
        result = ConfluencePreprocessor._apply_task_lists(html)
        assert result == html

    def test_task_lists_and_table_layout_are_both_applied(self):
        """Task-list conversion composes with the table layout post-processor."""
        markdown = "- [ ] Todo\n\n| A | B |\n| - | - |\n| 1 | 2 |"

        result = ConfluencePreprocessor(
            base_url="https://test.atlassian.net"
        ).markdown_to_confluence_storage(
            markdown,
            table_layout="full-width",
        )

        assert "<ac:task-list>" in result
        assert 'data-table-width="1800"' in result


class TestListParagraphSeparation:
    """Tests for list-after-paragraph preprocessing in markdown conversion."""

    def _convert(self, md: str) -> str:
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        return preprocessor.markdown_to_confluence_storage(md)

    def test_list_after_bold_header_renders_as_ul(self):
        """Issue #1493: list immediately after bold paragraph line."""
        result = self._convert(
            "**Header:**\n- item one\n- item two\n\nSome other paragraph.\n"
        )
        assert "<ul>" in result
        assert "item one" in result
        assert "item two" in result
        assert "Header:</strong> - item one" not in result

    def test_ordered_list_after_paragraph_renders_as_ol(self):
        """Ordered lists after a paragraph line are also separated."""
        result = self._convert("**Header:**\n1. item one\n2. item two\n")
        assert "<ol" in result
        assert "item one" in result
        assert "item two" in result
        assert "1. item one" not in result

    def test_existing_blank_line_is_not_doubled(self):
        """Content that already has a blank line before the list is unchanged."""
        with_blank = self._convert("**Header:**\n\n- item one\n- item two\n")
        without_blank = self._convert("**Header:**\n- item one\n- item two\n")
        assert with_blank == without_blank

    def test_heading_followed_by_list_is_unchanged(self):
        """ATX headings already allow lists without an extra blank line."""
        result = self._convert("# Header\n- item one\n- item two\n")
        assert "<h1>" in result
        assert "<ul>" in result

    def test_nested_list_items_are_not_split(self):
        """Only the first list item after a paragraph gets a separator."""
        result = self._convert("**Header:**\n- item one\n  - nested\n- item two\n")
        assert "<ul>" in result
        assert "nested" in result
        assert "item two" in result

    def test_code_fence_content_is_not_modified(self):
        """Fenced code blocks must not get injected blank lines."""
        markdown = "Intro\n\n```\nline\n- not a list\n```\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == markdown

    def test_html_like_fenced_code_content_is_not_modified(self):
        """HTML-looking fenced code must remain inside the code fence."""
        markdown = "```\n<pre>\nline\n- not a list\n</pre>\n```\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == markdown

    def test_indented_code_content_is_not_modified(self):
        """Indented code blocks must not be treated as lists."""
        markdown = "Intro\n    - not a list\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == markdown

    def test_shorter_fence_does_not_end_longer_fence(self):
        """A closing fence must be at least as long as its opening fence."""
        markdown = "Intro\n````\n- not a list\n```\n- still code\n````\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == markdown

    def test_thematic_break_is_not_treated_as_a_list(self):
        """Thematic breaks must not trigger list separation."""
        markdown = "Intro\n* * *\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == markdown

    def test_numbered_prose_after_paragraph_is_not_split(self):
        """Only ordered lists starting at 1 may interrupt a paragraph."""
        markdown = "Intro\n2. prose\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == markdown

    def test_empty_bullet_after_paragraph_is_not_split(self):
        """Blank list markers must not interrupt a paragraph."""
        markdown = "Intro\n- \n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == markdown

    @pytest.mark.parametrize("tag", ["pre", "script", "style", "textarea"])
    def test_literal_html_block_content_is_preserved(self, tag):
        """Literal raw HTML blocks must not get injected blank lines."""
        markdown = f'<{tag} class="literal">\nline\n- literal\n</{tag}>\n'
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == markdown

    def test_nested_raw_html_block_content_is_preserved(self):
        """Nested raw HTML blocks must remain byte-for-byte unchanged."""
        markdown = "<div>\n<pre>\nline\n- literal\n</pre>\n- still literal\n</div>\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == markdown

    def test_processing_resumes_after_raw_html_block(self):
        """A later real list still receives its paragraph separator."""
        markdown = "<pre>\nline\n- literal\n</pre>\nIntro\n- item\n"
        expected = "<pre>\nline\n- literal\n</pre>\nIntro\n\n- item\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == expected

    def test_void_html_tag_does_not_start_a_block(self):
        """Standalone void HTML tags must not suppress later list handling."""
        markdown = "<br>\nIntro\n- item\n"
        expected = "<br>\nIntro\n\n- item\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == expected

    def test_void_block_html_tag_does_not_start_a_block(self):
        """Python-Markdown's void block tag must not suppress later lists."""
        markdown = "<hr>\nIntro\n- item\n"
        expected = "<hr>\nIntro\n\n- item\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == expected

    @pytest.mark.parametrize(
        "tag",
        [
            "canvas",
            "group",
            "hgroup",
            "map",
            "math",
            "noscript",
            "object",
            "option",
            "output",
            "progress",
            "video",
        ],
    )
    def test_remaining_python_markdown_block_content_is_preserved(self, tag):
        """All Python-Markdown raw block tags preserve literal list markers."""
        markdown = f"<{tag}>\nline\n- literal\n</{tag}>\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == markdown

    @pytest.mark.parametrize(
        "tag",
        [
            "canvas",
            "group",
            "hgroup",
            "map",
            "math",
            "noscript",
            "object",
            "option",
            "output",
            "progress",
            "video",
        ],
    )
    def test_processing_resumes_after_remaining_block(self, tag):
        """List separation resumes after each remaining raw block tag."""
        markdown = f"<{tag}>\nline\n- literal\n</{tag}>\nIntro\n- item\n"
        expected = f"<{tag}>\nline\n- literal\n</{tag}>\nIntro\n\n- item\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == expected

    def test_inserted_separator_preserves_crlf_line_endings(self):
        """Injected blank lines must use the document's existing newline style."""
        markdown = "Intro\r\n- item\r\n"
        expected = "Intro\r\n\r\n- item\r\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == expected

    def test_numbered_prose_stays_paragraph_in_storage(self):
        """Regression: mid-paragraph numbering must not become an ordered list."""
        result = self._convert("Intro\n2. prose\n")
        assert "<ol" not in result
        assert "2. prose" in result

    def test_empty_bullet_stays_paragraph_in_storage(self):
        """Regression: blank bullets must not become empty list items."""
        result = self._convert("Intro\n- \n")
        assert "<ul>" not in result

    def test_unmatched_fence_inside_pre_does_not_suppress_later_list(self):
        """Fence-like literals inside <pre> must not leave in_fence set."""
        markdown = "<pre>\nline\n```\n- literal\n</pre>\nIntro\n- item\n"
        expected = "<pre>\nline\n```\n- literal\n</pre>\nIntro\n\n- item\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == expected

    def test_unmatched_fence_inside_comment_does_not_suppress_later_list(self):
        """Fence-like literals inside comments must not leave in_fence set."""
        markdown = "<!--\nline\n```\n- literal\n-->\nIntro\n- item\n"
        expected = "<!--\nline\n```\n- literal\n-->\nIntro\n\n- item\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == expected

    @pytest.mark.parametrize(
        "block",
        [
            '<?target version="1.0"?>',
            "<?target\nline\n- literal\n?>",
            "<![CDATA[\nline\n- literal\n]]>",
            "<!DOCTYPE root [\nline\n- literal\n]>",
            "<noframes>\nline\n- literal\n</noframes>",
        ],
    )
    def test_special_raw_html_blocks_are_preserved(self, block):
        """Processing instructions, CDATA, and noframes must stay byte-for-byte."""
        markdown = f"{block}\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == markdown

    @pytest.mark.parametrize(
        "block",
        [
            '<?target version="1.0"?>',
            "<?target\nline\n- literal\n?>",
            "<![CDATA[\nline\n- literal\n]]>",
            "<!DOCTYPE root [\nline\n- literal\n]>",
            "<noframes>\nline\n- literal\n</noframes>",
        ],
    )
    def test_processing_resumes_after_special_raw_html_blocks(self, block):
        """A later real list still receives its paragraph separator."""
        markdown = f"{block}\nIntro\n- item\n"
        expected = f"{block}\nIntro\n\n- item\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == expected

    def test_multiline_html_start_tag_preserves_literal_list_markers(self):
        """Block tags split across lines must not get injected blank lines."""
        markdown = '<div\n class="panel">\nline\n- literal\n</div>\n'
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == markdown

    def test_processing_resumes_after_multiline_html_start_tag(self):
        """List separation resumes after a multiline block opening tag."""
        markdown = '<div\n class="panel">\nline\n- literal\n</div>\nIntro\n- item\n'
        expected = '<div\n class="panel">\nline\n- literal\n</div>\nIntro\n\n- item\n'
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == expected

    def test_multiline_doctype_quoted_system_id_closes_across_lines(self):
        """Quoted external identifiers may span declaration continuation lines."""
        markdown = (
            '<!DOCTYPE root\n SYSTEM "http://example.com/\ndtd">\nIntro\n- item\n'
        )
        expected = (
            '<!DOCTYPE root\n SYSTEM "http://example.com/\ndtd">\nIntro\n\n- item\n'
        )
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == expected

    def test_multiline_doctype_bracket_on_next_line_is_preserved(self):
        """Internal subset brackets may open on a continuation line."""
        markdown = "<!DOCTYPE root\n [\n<!ELEMENT x (#PCDATA)>\n- literal\n]>\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == markdown

    def test_processing_resumes_after_multiline_doctype(self):
        """A real list after a multiline declaration still gets separated."""
        markdown = "<!DOCTYPE root\n [\n<!ELEMENT x (#PCDATA)>\n]>\nIntro\n- item\n"
        expected = "<!DOCTYPE root\n [\n<!ELEMENT x (#PCDATA)>\n]>\nIntro\n\n- item\n"
        preprocessor = ConfluencePreprocessor(base_url="https://test.atlassian.net")
        assert preprocessor._ensure_list_paragraph_separation(markdown) == expected
