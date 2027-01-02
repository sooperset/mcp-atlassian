"""
Tests for the ADF (Atlassian Document Format) parser.

These tests validate the conversion of ADF content to plain text,
including handling of various inline and block node types,
and the reverse conversion from Markdown to ADF.
"""

import re
import time
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from src.mcp_atlassian.models.jira.adf import (
    adf_to_markdown,
    adf_to_text,
    extract_top_level_media_nodes,
    markdown_to_adf,
    merge_adf_with_preserved_media,
)


class TestAdfToText:
    """Tests for the adf_to_text function."""

    # Basic input handling

    def test_none_input(self):
        """Test that None input returns None."""
        assert adf_to_text(None) is None

    def test_string_input(self):
        """Test that string input is returned as-is."""
        assert adf_to_text("plain text") == "plain text"

    def test_empty_dict(self):
        """Test that empty dict returns None."""
        assert adf_to_text({}) is None

    def test_empty_list(self):
        """Test that empty list returns None."""
        assert adf_to_text([]) is None

    # Text node tests

    def test_text_node(self):
        """Test basic text node extraction."""
        node = {"type": "text", "text": "Hello, World!"}
        assert adf_to_text(node) == "Hello, World!"

    def test_text_node_empty(self):
        """Test text node with empty text."""
        node = {"type": "text", "text": ""}
        assert adf_to_text(node) == ""

    def test_text_node_missing_text(self):
        """Test text node without text field."""
        node = {"type": "text"}
        assert adf_to_text(node) == ""

    # hardBreak node tests

    def test_hard_break_node(self):
        """Test hardBreak node returns newline."""
        node = {"type": "hardBreak"}
        assert adf_to_text(node) == "\n"

    # Mention node tests

    def test_mention_with_text(self):
        """Test mention node with text attribute."""
        node = {
            "type": "mention",
            "attrs": {"id": "user123", "text": "@John Doe", "userType": "DEFAULT"},
        }
        assert adf_to_text(node) == "@John Doe"

    def test_mention_without_text(self):
        """Test mention node falls back to id."""
        node = {"type": "mention", "attrs": {"id": "user123"}}
        assert adf_to_text(node) == "@user123"

    def test_mention_without_attrs(self):
        """Test mention node with missing attrs."""
        node = {"type": "mention"}
        assert adf_to_text(node) == "@unknown"

    # Emoji node tests

    def test_emoji_with_text(self):
        """Test emoji node with unicode text."""
        node = {
            "type": "emoji",
            "attrs": {"shortName": ":smile:", "text": "😄"},
        }
        assert adf_to_text(node) == "😄"

    def test_emoji_without_text(self):
        """Test emoji node falls back to shortName."""
        node = {"type": "emoji", "attrs": {"shortName": ":custom_emoji:"}}
        assert adf_to_text(node) == ":custom_emoji:"

    def test_emoji_without_attrs(self):
        """Test emoji node with missing attrs."""
        node = {"type": "emoji"}
        assert adf_to_text(node) == ""

    # Date node tests

    def test_date_node(self):
        """Test date node formats timestamp correctly."""
        # 1582152559000 = 2020-02-19 21:49:19 UTC
        node = {"type": "date", "attrs": {"timestamp": "1582152559000"}}
        assert adf_to_text(node) == "2020-02-19"

    def test_date_node_integer_timestamp(self):
        """Test date node with integer timestamp."""
        node = {"type": "date", "attrs": {"timestamp": 1582152559000}}
        assert adf_to_text(node) == "2020-02-19"

    def test_date_node_invalid_timestamp(self):
        """Test date node with invalid timestamp returns raw value."""
        node = {"type": "date", "attrs": {"timestamp": "not-a-number"}}
        assert adf_to_text(node) == "not-a-number"

    def test_date_node_missing_timestamp(self):
        """Test date node without timestamp."""
        node = {"type": "date", "attrs": {}}
        assert adf_to_text(node) == ""

    def test_date_node_without_attrs(self):
        """Test date node with missing attrs."""
        node = {"type": "date"}
        assert adf_to_text(node) == ""

    def test_date_node_overflow_timestamp(self):
        """Regression test for #1033: overflow timestamps must not crash.

        On Windows, datetime.fromtimestamp raises OverflowError for sentinel
        timestamps (year 9999). adf_to_text should fall back to the raw string.
        """
        node = {"type": "date", "attrs": {"timestamp": "253402300799000"}}
        mock_dt = MagicMock()
        mock_dt.fromtimestamp.side_effect = OverflowError(
            "timestamp too large to convert to C _PyTime_t"
        )
        with patch("src.mcp_atlassian.models.jira.adf.datetime", mock_dt):
            result = adf_to_text(node)
            assert result == "253402300799000"

    # Status node tests

    def test_status_node(self):
        """Test status node wraps text in brackets."""
        node = {
            "type": "status",
            "attrs": {"text": "In Progress", "color": "yellow"},
        }
        assert adf_to_text(node) == "[In Progress]"

    def test_status_node_empty_text(self):
        """Test status node with empty text."""
        node = {"type": "status", "attrs": {"text": "", "color": "neutral"}}
        assert adf_to_text(node) == "[]"

    def test_status_node_without_attrs(self):
        """Test status node with missing attrs."""
        node = {"type": "status"}
        assert adf_to_text(node) == "[]"

    # inlineCard node tests

    def test_inline_card_with_url(self):
        """Test inlineCard node extracts URL."""
        node = {"type": "inlineCard", "attrs": {"url": "https://example.com"}}
        assert adf_to_text(node) == "https://example.com"

    def test_inline_card_with_data_url(self):
        """Test inlineCard node extracts URL from data."""
        node = {
            "type": "inlineCard",
            "attrs": {"data": {"url": "https://jira.example.com/issue/PROJ-123"}},
        }
        assert adf_to_text(node) == "https://jira.example.com/issue/PROJ-123"

    def test_inline_card_with_data_name(self):
        """Test inlineCard node falls back to name from data."""
        node = {
            "type": "inlineCard",
            "attrs": {"data": {"name": "PROJ-123: Fix bug"}},
        }
        assert adf_to_text(node) == "PROJ-123: Fix bug"

    def test_inline_card_empty(self):
        """Test inlineCard node with no data."""
        node = {"type": "inlineCard", "attrs": {}}
        assert adf_to_text(node) == ""

    def test_inline_card_without_attrs(self):
        """Test inlineCard node with missing attrs."""
        node = {"type": "inlineCard"}
        assert adf_to_text(node) == ""

    # codeBlock node tests

    def test_code_block(self):
        """Test codeBlock node wraps content in backticks."""
        node = {
            "type": "codeBlock",
            "attrs": {"language": "python"},
            "content": [{"type": "text", "text": "print('hello')"}],
        }
        assert adf_to_text(node) == "```\nprint('hello')\n```"

    def test_code_block_multiline(self):
        """Test codeBlock node with multiline content."""
        node = {
            "type": "codeBlock",
            "content": [{"type": "text", "text": "line1\nline2\nline3"}],
        }
        assert adf_to_text(node) == "```\nline1\nline2\nline3\n```"

    def test_code_block_empty(self):
        """Test codeBlock node with no content."""
        node = {"type": "codeBlock", "content": []}
        assert adf_to_text(node) == "```\n\n```"

    def test_code_block_without_content(self):
        """Test codeBlock node without content field."""
        node = {"type": "codeBlock"}
        assert adf_to_text(node) == "```\n\n```"

    # Nested content tests

    def test_paragraph_with_text(self):
        """Test paragraph node with nested text."""
        node = {
            "type": "paragraph",
            "content": [{"type": "text", "text": "Hello, World!"}],
        }
        assert adf_to_text(node) == "Hello, World!"

    def test_document_with_paragraphs(self):
        """Test full document structure."""
        doc = {
            "type": "doc",
            "version": 1,
            "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": "First"}]},
                {"type": "paragraph", "content": [{"type": "text", "text": "Second"}]},
            ],
        }
        assert adf_to_text(doc) == "First\nSecond"

    def test_paragraph_with_mixed_content(self):
        """Test paragraph with text, mention, and emoji."""
        node = {
            "type": "paragraph",
            "content": [
                {"type": "text", "text": "Hello "},
                {"type": "mention", "attrs": {"id": "123", "text": "@John"}},
                {"type": "text", "text": " "},
                {"type": "emoji", "attrs": {"shortName": ":wave:", "text": "👋"}},
            ],
        }
        assert adf_to_text(node) == "Hello \n@John\n \n👋"

    def test_list_of_text_nodes(self):
        """Test list of text nodes joins with newlines."""
        nodes = [
            {"type": "text", "text": "Line 1"},
            {"type": "text", "text": "Line 2"},
        ]
        assert adf_to_text(nodes) == "Line 1\nLine 2"

    # Edge cases

    def test_unknown_node_type(self):
        """Test unknown node type without content returns None."""
        node = {"type": "unknownNode"}
        assert adf_to_text(node) is None

    def test_unknown_node_with_content(self):
        """Test unknown node type with content processes recursively."""
        node = {
            "type": "unknownNode",
            "content": [{"type": "text", "text": "nested text"}],
        }
        assert adf_to_text(node) == "nested text"

    def test_deeply_nested_content(self):
        """Test deeply nested ADF structure."""
        node = {
            "type": "doc",
            "content": [
                {
                    "type": "bulletList",
                    "content": [
                        {
                            "type": "listItem",
                            "content": [
                                {
                                    "type": "paragraph",
                                    "content": [{"type": "text", "text": "Item 1"}],
                                }
                            ],
                        }
                    ],
                }
            ],
        }
        assert adf_to_text(node) == "Item 1"


def _doc(*blocks: dict[str, Any]) -> dict[str, Any]:
    return {"type": "doc", "version": 1, "content": list(blocks)}


def _para(*inline: dict[str, Any]) -> dict[str, Any]:
    return {"type": "paragraph", "content": list(inline)}


def _text(text: str, *marks: dict[str, Any]) -> dict[str, Any]:
    node: dict[str, Any] = {"type": "text", "text": text}
    if marks:
        node["marks"] = list(marks)
    return node


_CODE = {"type": "code"}
_STRONG = {"type": "strong"}
_EM = {"type": "em"}


def _link(href: str) -> dict[str, Any]:
    return {"type": "link", "attrs": {"href": href}}


class TestAdfToMarkdown:
    """Tests for the adf_to_markdown function."""

    def test_none_input(self):
        assert adf_to_markdown(None) is None

    def test_string_input(self):
        assert adf_to_markdown("already text") == "already text"

    def test_empty_doc(self):
        assert adf_to_markdown(_doc()) is None

    def test_inline_text_stays_on_one_line(self):
        doc = _doc(_para(_text("see "), _text("this", _STRONG), _text(" now")))
        assert adf_to_markdown(doc) == "see **this** now"

    def test_code_mark_keeps_underscores(self):
        """Regression for #1340: identifiers in code spans must survive."""
        doc = _doc(
            _para(_text("see "), _text("classify_check_reach", _CODE), _text(" ok"))
        )
        assert adf_to_markdown(doc) == "see `classify_check_reach` ok"

    def test_plain_underscores_plus_and_tilde_are_kept(self):
        doc = _doc(_para(_text("parameter_group_sync took ~155s, +0.095")))
        assert adf_to_markdown(doc) == "parameter_group_sync took ~155s, +0.095"

    def test_code_span_containing_backtick(self):
        doc = _doc(_para(_text("a`b", _CODE)))
        assert adf_to_markdown(doc) == "``a`b``"

    def test_code_span_starting_with_backtick(self):
        doc = _doc(_para(_text("`x", _CODE)))
        assert adf_to_markdown(doc) == "`` `x ``"

    def test_emphasis_keeps_edge_whitespace_outside(self):
        doc = _doc(_para(_text("a"), _text(" bold ", _STRONG), _text("b")))
        assert adf_to_markdown(doc) == "a **bold** b"

    def test_combined_marks(self):
        doc = _doc(_para(_text("x", _STRONG, _EM, {"type": "strike"})))
        assert adf_to_markdown(doc) == "~~***x***~~"

    def test_link(self):
        doc = _doc(_para(_text("PR", _link("https://example.com/pr/1"))))
        assert adf_to_markdown(doc) == "[PR](https://example.com/pr/1)"

    def test_link_spanning_styled_nodes_renders_once(self):
        href = "https://example.com"
        doc = _doc(
            _para(
                _text("see ", _link(href)),
                _text("docs", _link(href), _STRONG),
                _text(" here"),
            )
        )
        assert adf_to_markdown(doc) == "[see **docs**](https://example.com) here"

    def test_link_destination_percent_encodes_parentheses(self):
        doc = _doc(_para(_text("wiki", _link("https://e.x/Foo_(bar)?q=)"))))
        assert adf_to_markdown(doc) == "[wiki](https://e.x/Foo_%28bar%29?q=%29)"

    def test_link_with_parentheses_round_trips_href(self):
        href = "https://e.x/Foo_(bar)"
        doc = _doc(_para(_text("wiki", _link(href))))
        back = markdown_to_adf(adf_to_markdown(doc) or "")
        stored = back["content"][0]["content"][0]["marks"][0]["attrs"]["href"]
        assert stored == "https://e.x/Foo_%28bar%29"

    def test_link_label_with_closing_bracket_renders_as_text(self):
        doc = _doc(_para(_text("[PROJ-1] Fix login", _link("https://e.x/a_(b)"))))
        markdown = adf_to_markdown(doc)
        assert markdown == "[PROJ-1] Fix login (https://e.x/a_(b))"
        back = markdown_to_adf(markdown or "")
        assert back["content"][0]["content"] == [_text(markdown or "")]

    def test_link_label_with_opening_bracket_stays_a_link(self):
        doc = _doc(_para(_text("x[y", _link("/docs"))))
        assert adf_to_markdown(doc) == "[x[y](/docs)"

    def test_link_with_code_label(self):
        doc = _doc(_para(_text("run_job", _link("https://e.x/j"), _CODE)))
        assert adf_to_markdown(doc) == "[`run_job`](https://e.x/j)"

    def test_hard_break(self):
        doc = _doc(_para(_text("one"), {"type": "hardBreak"}, _text("two")))
        assert adf_to_markdown(doc) == "one\ntwo"

    def test_paragraphs_are_separated_by_blank_line(self):
        doc = _doc(_para(_text("one")), _para(_text("two")))
        assert adf_to_markdown(doc) == "one\n\ntwo"

    def test_inline_atoms(self):
        doc = _doc(
            _para(
                {"type": "mention", "attrs": {"id": "1", "text": "@Ann"}},
                _text(" "),
                {"type": "status", "attrs": {"text": "DONE"}},
                _text(" "),
                {"type": "inlineCard", "attrs": {"url": "https://e.x/c"}},
            )
        )
        assert adf_to_markdown(doc) == "@[Ann](accountid:1) [DONE] https://e.x/c"

    def test_heading(self):
        doc = _doc(
            {"type": "heading", "attrs": {"level": 2}, "content": [_text("Fix")]}
        )
        assert adf_to_markdown(doc) == "## Fix"

    def test_code_block_with_language(self):
        doc = _doc(
            {
                "type": "codeBlock",
                "attrs": {"language": "sql"},
                "content": [_text("SELECT a_b\nFROM t;")],
            }
        )
        assert adf_to_markdown(doc) == "```sql\nSELECT a_b\nFROM t;\n```"

    def test_code_block_containing_fence(self):
        doc = _doc({"type": "codeBlock", "content": [_text("```\nx\n```")]})
        assert adf_to_markdown(doc) == "````\n```\nx\n```\n````"

    def test_ordered_list_with_start_and_nested_bullets(self):
        nested = {
            "type": "bulletList",
            "content": [{"type": "listItem", "content": [_para(_text("inner"))]}],
        }
        doc = _doc(
            {
                "type": "orderedList",
                "attrs": {"order": 3},
                "content": [
                    {"type": "listItem", "content": [_para(_text("a")), nested]},
                    {"type": "listItem", "content": [_para(_text("b"))]},
                ],
            }
        )
        assert adf_to_markdown(doc) == "3. a\n   - inner\n4. b"

    def test_list_item_paragraphs_keep_blank_line(self):
        nested = {
            "type": "bulletList",
            "content": [{"type": "listItem", "content": [_para(_text("inner"))]}],
        }
        doc = _doc(
            {
                "type": "bulletList",
                "content": [
                    {
                        "type": "listItem",
                        "content": [
                            _para(_text("first")),
                            _para(_text("second")),
                            nested,
                        ],
                    }
                ],
            }
        )
        assert adf_to_markdown(doc) == "- first\n\n  second\n  - inner"

    def test_task_list(self):
        doc = _doc(
            {
                "type": "taskList",
                "content": [
                    {
                        "type": "taskItem",
                        "attrs": {"state": "DONE"},
                        "content": [_text("done")],
                    },
                    {
                        "type": "taskItem",
                        "attrs": {"state": "TODO"},
                        "content": [_text("todo")],
                    },
                ],
            }
        )
        assert adf_to_markdown(doc) == "- [x] done\n- [ ] todo"

    def test_blockquote(self):
        doc = _doc(
            {"type": "blockquote", "content": [_para(_text("a")), _para(_text("b"))]}
        )
        assert adf_to_markdown(doc) == "> a\n>\n> b"

    def test_table_escapes_pipes(self):
        def cell(kind: str, text: str) -> dict[str, Any]:
            return {"type": kind, "content": [_para(_text(text))]}

        doc = _doc(
            {
                "type": "table",
                "content": [
                    {
                        "type": "tableRow",
                        "content": [cell("tableHeader", "k"), cell("tableHeader", "v")],
                    },
                    {
                        "type": "tableRow",
                        "content": [cell("tableCell", "a|b"), cell("tableCell", "c")],
                    },
                ],
            }
        )
        assert adf_to_markdown(doc) == "| k | v |\n| --- | --- |\n| a\\|b | c |"

    def test_rule_panel_and_expand(self):
        doc = _doc(
            {"type": "rule"},
            {
                "type": "panel",
                "attrs": {"panelType": "warning"},
                "content": [_para(_text("careful"))],
            },
            {
                "type": "expand",
                "attrs": {"title": "More"},
                "content": [_para(_text("hidden"))],
            },
        )
        assert adf_to_markdown(doc) == (
            "---\n\n:::warning\ncareful\n:::\n\n{expand:More}\nhidden\n{expand}"
        )

    def test_media_is_skipped(self):
        doc = _doc(
            _para(_text("before")),
            {
                "type": "mediaSingle",
                "content": [{"type": "media", "attrs": {"id": "1", "type": "file"}}],
            },
        )
        assert adf_to_markdown(doc) == "before"

    @pytest.mark.parametrize(
        "markdown",
        [
            "see `classify_check_reach` ok",
            "The function `find_provider_by_url` in `provider_conflict_checker.py`",
            "A **bold** and *italic* and ~~gone~~ word",
            "Read [the docs](https://example.com/a_b_c) first",
            "## Heading\n\nBody text",
            "- one\n- two",
            "1. first\n2. second",
            "- [ ] open\n- [x] closed",
            "```sql\nUPDATE t SET a_b = 1;\n```",
            "> quoted",
            "| a | b |\n| --- | --- |\n| 1 | 2 |",
        ],
    )
    def test_round_trip_from_markdown(self, markdown: str):
        assert adf_to_markdown(markdown_to_adf(markdown)) == markdown


class TestMarkdownToAdf:
    """Tests for the markdown_to_adf function."""

    def _assert_valid_adf(self, result: dict) -> None:
        """Helper: assert the result is a valid ADF document."""
        assert result["version"] == 1
        assert result["type"] == "doc"
        assert isinstance(result["content"], list)

    # -- Structure -----------------------------------------------------------

    def test_structure(self):
        """Any input always produces version:1, type:doc, content:[...]."""
        result = markdown_to_adf("anything")
        self._assert_valid_adf(result)

    # -- Empty / whitespace -------------------------------------------------

    def test_empty_string(self):
        """Empty string produces a minimal ADF doc with an empty paragraph."""
        result = markdown_to_adf("")
        self._assert_valid_adf(result)
        assert len(result["content"]) >= 1
        assert result["content"][0]["type"] == "paragraph"

    # -- Paragraphs ---------------------------------------------------------

    def test_simple_paragraph(self):
        """Plain text becomes a paragraph with a text node."""
        result = markdown_to_adf("Hello world")
        self._assert_valid_adf(result)
        para = result["content"][0]
        assert para["type"] == "paragraph"
        texts = [n["text"] for n in para["content"] if n["type"] == "text"]
        assert "Hello world" in " ".join(texts)

    # -- Headings -----------------------------------------------------------

    @pytest.mark.parametrize(
        "md, level",
        [
            ("# H1", 1),
            ("## H2", 2),
            ("### H3", 3),
            ("#### H4", 4),
            ("##### H5", 5),
            ("###### H6", 6),
        ],
        ids=[f"heading_h{i}" for i in range(1, 7)],
    )
    def test_headings(self, md: str, level: int):
        """Headings produce heading nodes with the correct level attr."""
        result = markdown_to_adf(md)
        heading = result["content"][0]
        assert heading["type"] == "heading"
        assert heading["attrs"]["level"] == level

    # -- Inline formatting --------------------------------------------------

    def test_bold(self):
        """**bold** text gets a strong mark."""
        result = markdown_to_adf("**bold**")
        para = result["content"][0]
        bold_nodes = [
            n
            for n in para["content"]
            if n["type"] == "text"
            and any(m["type"] == "strong" for m in n.get("marks", []))
        ]
        assert len(bold_nodes) >= 1
        assert bold_nodes[0]["text"] == "bold"

    def test_italic(self):
        """*italic* text gets an em mark."""
        result = markdown_to_adf("*italic*")
        para = result["content"][0]
        italic_nodes = [
            n
            for n in para["content"]
            if n["type"] == "text"
            and any(m["type"] == "em" for m in n.get("marks", []))
        ]
        assert len(italic_nodes) >= 1
        assert italic_nodes[0]["text"] == "italic"

    def test_inline_code(self):
        """`code` text gets a code mark."""
        result = markdown_to_adf("`code`")
        para = result["content"][0]
        code_nodes = [
            n
            for n in para["content"]
            if n["type"] == "text"
            and any(m["type"] == "code" for m in n.get("marks", []))
        ]
        assert len(code_nodes) >= 1
        assert code_nodes[0]["text"] == "code"

    def test_strikethrough(self):
        """~~strike~~ text gets a strike mark."""
        result = markdown_to_adf("~~strike~~")
        para = result["content"][0]
        strike_nodes = [
            n
            for n in para["content"]
            if n["type"] == "text"
            and any(m["type"] == "strike" for m in n.get("marks", []))
        ]
        assert len(strike_nodes) >= 1
        assert strike_nodes[0]["text"] == "strike"

    # -- Links --------------------------------------------------------------

    def test_link(self):
        """[text](url) produces a text node with a link mark."""
        result = markdown_to_adf("[click here](https://example.com)")
        para = result["content"][0]
        link_nodes = [
            n
            for n in para["content"]
            if n["type"] == "text"
            and any(m["type"] == "link" for m in n.get("marks", []))
        ]
        assert len(link_nodes) >= 1
        assert link_nodes[0]["text"] == "click here"
        link_mark = next(m for m in link_nodes[0]["marks"] if m["type"] == "link")
        assert link_mark["attrs"]["href"] == "https://example.com"

    @pytest.mark.parametrize("path", ["a(b)c", "a(b(c)d)e"])
    def test_adf_roundtrip_link_destination(self, path: str) -> None:
        url = f"https://x.invalid/{path}"
        doc = markdown_to_adf(f"[a]({url})")
        (link,) = doc["content"][0]["content"]
        assert link["marks"] == [{"type": "link", "attrs": {"href": url}}]
        assert adf_to_text(doc) == "a"

    def test_adf_roundtrip_link_destination_with_title(self) -> None:
        url = "https://x.invalid/a(b)c"
        doc = markdown_to_adf(f'[a]({url} "title")')
        (link,) = doc["content"][0]["content"]
        assert link["marks"][0]["attrs"] == {"href": url, "title": "title"}
        assert adf_to_text(doc) == "a"

    def test_link_title(self) -> None:
        """An optional title follows the URL and is not part of it."""
        for markdown, href, title in (
            (
                '[docs](https://example.com/p "Docs home")',
                "https://example.com/p",
                "Docs home",
            ),
            (
                "[docs](https://example.com/p 'Docs home')",
                "https://example.com/p",
                "Docs home",
            ),
            (
                "[docs](https://example.com/p (Docs home))",
                "https://example.com/p",
                "Docs home",
            ),
            # CommonMark allows whitespace between the title and the paren.
            (
                '[docs](https://example.com/p "Docs home" )',
                "https://example.com/p",
                "Docs home",
            ),
            (
                "[docs](https://example.com/p 'Docs home' )",
                "https://example.com/p",
                "Docs home",
            ),
            (
                "[docs](https://example.com/p (Docs home) )",
                "https://example.com/p",
                "Docs home",
            ),
            # A quoted title may hold the paren that would end the link.
            (
                '[docs](https://example.com/p "Docs (home)")',
                "https://example.com/p",
                "Docs (home)",
            ),
        ):
            para = markdown_to_adf(markdown)["content"][0]
            nodes = [n for n in para["content"] if n["type"] == "text"]
            mark = next(m for m in nodes[0]["marks"] if m["type"] == "link")
            assert mark["attrs"]["href"] == href, markdown
            assert mark["attrs"]["title"] == title, markdown
            # The paren form used to leave a stray ")" behind.
            assert len(nodes) == 1, markdown

    def test_link_without_title(self) -> None:
        """A URL containing a space still resolves as one href."""
        para = markdown_to_adf("[docs](https://example.com/a b)")["content"][0]
        mark = next(
            m
            for n in para["content"]
            if n["type"] == "text"
            for m in n.get("marks", [])
            if m["type"] == "link"
        )
        assert mark["attrs"]["href"] == "https://example.com/a b"
        assert "title" not in mark["attrs"]

    @pytest.mark.parametrize(
        "markdown",
        [
            "[a](x" + " " * 30000 + "y",
            "[a](x" + " " * 30000 + '"y)',
            "[a](x" + (" " * 300 + "a") * 100 + " ()",
        ],
        ids=["unclosed", "unclosed-title", "spaced-href"],
    )
    def test_long_link_bodies_convert_quickly(self, markdown: str) -> None:
        """Long link bodies, closed or not, convert without backtracking."""
        start = time.perf_counter()
        markdown_to_adf(markdown)
        assert time.perf_counter() - start < 1.0

    @pytest.mark.parametrize(
        ("markdown", "expected_text"),
        [
            ("![diagram](https://example.com/d.png)", "diagram"),
            ("![](https://example.com/d.png)", "https://example.com/d.png"),
            ("![ ](https://example.com/d.png)", "https://example.com/d.png"),
        ],
    )
    def test_image_becomes_link_without_stray_bang(
        self, markdown: str, expected_text: str
    ) -> None:
        """![alt](url) is kept as a link to the image, with no stray '!'."""
        result = markdown_to_adf(markdown)
        assert result["content"][0]["content"] == [
            {
                "type": "text",
                "text": expected_text,
                "marks": [
                    {"type": "link", "attrs": {"href": "https://example.com/d.png"}}
                ],
            }
        ]

    @pytest.mark.parametrize(
        ("markdown", "href", "title"),
        [
            (
                "![alt](https://example.com/a(b).png)",
                "https://example.com/a(b).png",
                None,
            ),
            (
                '![alt](https://example.com/d.png "Diagram")',
                "https://example.com/d.png",
                "Diagram",
            ),
            (
                '![alt](https://example.com/a(b).png "Diagram (v2)")',
                "https://example.com/a(b).png",
                "Diagram (v2)",
            ),
        ],
    )
    def test_image_source_reads_like_a_link_target(
        self, markdown: str, href: str, title: str | None
    ) -> None:
        """An image source may hold parentheses and carry a title, as a link's may."""
        attrs = {"href": href} if title is None else {"href": href, "title": title}
        assert markdown_to_adf(markdown)["content"][0]["content"] == [
            {"type": "text", "text": "alt", "marks": [{"type": "link", "attrs": attrs}]}
        ]

    def test_image_inside_text_and_list(self) -> None:
        """Images keep surrounding text and work in other blocks."""
        result = markdown_to_adf(
            "See ![chart](https://example.com/c.png) below.\n"
            "- ![](https://example.com/l.png)"
        )
        para, bullet_list = result["content"]
        assert [n["text"] for n in para["content"]] == ["See ", "chart", " below."]
        item_para = bullet_list["content"][0]["content"][0]
        assert item_para["content"][0]["text"] == "https://example.com/l.png"
        assert not any(
            "!" in n.get("text", "") for n in para["content"] + item_para["content"]
        )

    def test_exclamation_before_link_text_is_unchanged(self) -> None:
        """A '!' that is not image syntax stays as text."""
        result = markdown_to_adf("Done! [notes](https://example.com)")
        texts = [n["text"] for n in result["content"][0]["content"]]
        assert texts == ["Done! ", "notes"]

    # -- Mentions -----------------------------------------------------------

    def test_mention_modern_account_id(self):
        """[~accountid:712020:UUID] emits an ADF mention node with id attr."""
        account_id = "712020:1cfc6d16-950f-4096-8e57-f2c6c60d8ffa"
        result = markdown_to_adf(f"[~accountid:{account_id}]")
        para = result["content"][0]
        mentions = [n for n in para["content"] if n["type"] == "mention"]
        assert len(mentions) == 1
        assert mentions[0]["attrs"]["id"] == account_id

    def test_mention_legacy_account_id(self):
        """[~accountid:24-hex] (no 712020: prefix) is also accepted."""
        account_id = "6315cc7b3310c2492b5b1513"
        result = markdown_to_adf(f"[~accountid:{account_id}]")
        para = result["content"][0]
        mentions = [n for n in para["content"] if n["type"] == "mention"]
        assert len(mentions) == 1
        assert mentions[0]["attrs"]["id"] == account_id

    def test_mention_display_name_account_id(self) -> None:
        """@[Name](accountid:...) emits an ADF mention node with text attr."""
        account_id = "712020:abc-123-def-456"
        result = markdown_to_adf(f"@[John Doe](accountid:{account_id})")
        para = result["content"][0]
        mentions = [n for n in para["content"] if n["type"] == "mention"]
        assert len(mentions) == 1
        assert mentions[0]["attrs"] == {
            "id": account_id,
            "text": "@John Doe",
        }

    def test_mention_display_name_inline_with_link(self) -> None:
        """Display-name mentions coexist with normal Markdown links."""
        account_id = "712020:abc-def"
        result = markdown_to_adf(
            f"Ask @[Jane Doe](accountid:{account_id}) via "
            "[the runbook](https://example.com)."
        )
        para = result["content"][0]
        mentions = [n for n in para["content"] if n["type"] == "mention"]
        links = [
            n
            for n in para["content"]
            if n["type"] == "text"
            and any(m["type"] == "link" for m in n.get("marks", []))
        ]

        assert len(mentions) == 1
        assert mentions[0]["attrs"]["id"] == account_id
        assert mentions[0]["attrs"]["text"] == "@Jane Doe"
        assert len(links) == 1
        assert links[0]["text"] == "the runbook"

    def test_mixed_mention_syntaxes_in_one_paragraph(self) -> None:
        """Both supported mention syntaxes can appear in the same paragraph."""
        first = "712020:aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        second = "712020:bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        result = markdown_to_adf(f"@[Ada](accountid:{first}) and [~accountid:{second}]")
        para = result["content"][0]
        mentions = [n for n in para["content"] if n["type"] == "mention"]

        assert [n["attrs"]["id"] for n in mentions] == [first, second]
        assert mentions[0]["attrs"]["text"] == "@Ada"
        assert "text" not in mentions[1]["attrs"]

    def test_mention_inline_with_surrounding_text(self):
        """Mention preserves surrounding text nodes in the same paragraph."""
        account_id = "712020:abc-def"
        result = markdown_to_adf(f"hi [~accountid:{account_id}] please review")
        para = result["content"][0]
        types_in_order = [n["type"] for n in para["content"]]
        assert types_in_order == ["text", "mention", "text"]
        assert para["content"][0]["text"] == "hi "
        assert para["content"][1]["attrs"]["id"] == account_id
        assert para["content"][2]["text"] == " please review"

    def test_mention_does_not_swallow_regular_link(self):
        """[text](url) without the ~accountid: marker stays a link, not a mention."""
        result = markdown_to_adf("[click](https://example.com)")
        para = result["content"][0]
        mentions = [n for n in para["content"] if n["type"] == "mention"]
        links = [
            n
            for n in para["content"]
            if n["type"] == "text"
            and any(m["type"] == "link" for m in n.get("marks", []))
        ]
        assert mentions == []
        assert len(links) == 1

    def test_multiple_mentions_in_one_paragraph(self):
        """Several mentions in one line each get their own mention node."""
        a = "712020:aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
        b = "712020:bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
        result = markdown_to_adf(f"[~accountid:{a}] and [~accountid:{b}]")
        para = result["content"][0]
        mention_ids = [
            n["attrs"]["id"] for n in para["content"] if n["type"] == "mention"
        ]
        assert mention_ids == [a, b]

    @pytest.mark.parametrize(
        ("issue_key", "should_link"),
        [
            ("PROJ-123", True),
            ("B7-214-68901", True),
            ("B7-214--68901", False),
            ("B7-214-68901A", False),
        ],
    )
    def test_jira_issue_key_links_to_browse_url(
        self, issue_key: str, should_link: bool
    ) -> None:
        """Valid Jira issue keys become links without matching malformed keys."""
        result = markdown_to_adf(
            f"Blocked by {issue_key}.",
            jira_base_url="https://jira.example.com/",
        )
        para = result["content"][0]
        issue_node = next(n for n in para["content"] if issue_key in n.get("text", ""))
        link_marks = [m for m in issue_node.get("marks", []) if m["type"] == "link"]
        if should_link:
            assert link_marks[0]["attrs"]["href"] == (
                f"https://jira.example.com/browse/{issue_key}"
            )
        else:
            assert not link_marks

    # -- Code blocks --------------------------------------------------------

    def test_code_block_with_lang(self):
        """Fenced code block with language attr."""
        md = "```python\nprint('hi')\n```"
        result = markdown_to_adf(md)
        cb = next(n for n in result["content"] if n["type"] == "codeBlock")
        assert cb["attrs"]["language"] == "python"
        code_text = cb["content"][0]["text"]
        assert "print('hi')" in code_text

    def test_code_block_no_lang(self):
        """Fenced code block without language."""
        md = "```\nsome code\n```"
        result = markdown_to_adf(md)
        cb = next(n for n in result["content"] if n["type"] == "codeBlock")
        # language should be absent or empty
        lang = cb.get("attrs", {}).get("language", "")
        assert lang == "" or lang is None or "language" not in cb.get("attrs", {})

    @pytest.mark.parametrize(
        ("opener", "body", "closer"),
        [
            ("````markdown", "```python\nprint('hi')\n```", "````"),
            ("```markdown", "```python\nprint('hi')", "```` \t"),
        ],
    )
    def test_code_block_keeps_literal_fences(
        self, opener: str, body: str, closer: str
    ) -> None:
        result = markdown_to_adf(f"{opener}\n{body}\n{closer}\nAfter")
        block, after = result["content"]
        assert block["type"] == "codeBlock"
        assert block["attrs"]["language"] == "markdown"
        assert block["content"] == [{"type": "text", "text": body}]
        assert after["type"] == "paragraph"
        assert after["content"][0]["text"] == "After"

    # -- Lists --------------------------------------------------------------

    def test_bullet_list(self):
        """- items produce a bulletList with listItem > paragraph > text."""
        md = "- alpha\n- beta"
        result = markdown_to_adf(md)
        bl = next(n for n in result["content"] if n["type"] == "bulletList")
        items = bl["content"]
        assert len(items) == 2
        for item in items:
            assert item["type"] == "listItem"
            # listItem must contain paragraph (not bare text)
            assert item["content"][0]["type"] == "paragraph"

    def test_ordered_list(self):
        """1. items produce an orderedList with listItem > paragraph > text."""
        md = "1. first\n2. second"
        result = markdown_to_adf(md)
        ol = next(n for n in result["content"] if n["type"] == "orderedList")
        items = ol["content"]
        assert len(items) == 2
        for item in items:
            assert item["type"] == "listItem"
            assert item["content"][0]["type"] == "paragraph"

    @pytest.mark.parametrize(
        "md",
        [
            "1. first\n\n2. second\n\n3. third",
            "1. first\n\n1. second\n\n1. third",
        ],
    )
    def test_ordered_list_with_blank_lines(self, md: str) -> None:
        """Blank lines between items keep one loose ordered list."""
        result = markdown_to_adf(md)
        ordered_lists = [
            node for node in result["content"] if node["type"] == "orderedList"
        ]

        assert len(ordered_lists) == 1
        assert len(ordered_lists[0]["content"]) == 3

    @pytest.mark.parametrize(
        "md",
        [
            "- alpha\n\n- beta\n\n- gamma",
            "* alpha\n\n* beta\n\n* gamma",
        ],
    )
    def test_bullet_list_with_blank_lines(self, md: str) -> None:
        """Blank lines between items keep one loose bullet list (mirrors
        the ordered-list case above -- previously each item became its own
        single-item bulletList, e.g. GitHub #1695)."""
        result = markdown_to_adf(md)
        bullet_lists = [
            node for node in result["content"] if node["type"] == "bulletList"
        ]
        assert len(bullet_lists) == 1
        assert len(bullet_lists[0]["content"]) == 3

    def test_nested_bullet_list(self) -> None:
        """Indented bullet items nest under the preceding item instead of
        falling through to literal paragraph text (GitHub #1129)."""
        md = "* Fruits\n  * Apples\n  * Bananas"
        result = markdown_to_adf(md)
        assert len(result["content"]) == 1
        top = result["content"][0]
        assert top["type"] == "bulletList"
        assert len(top["content"]) == 1
        fruits_item = top["content"][0]
        assert fruits_item["content"][0]["type"] == "paragraph"
        nested = fruits_item["content"][1]
        assert nested["type"] == "bulletList"
        nested_texts = [
            item["content"][0]["content"][0]["text"] for item in nested["content"]
        ]
        assert nested_texts == ["Apples", "Bananas"]

    def test_nested_list_mixed_ordered_then_unordered(self) -> None:
        """An ordered parent can nest an unordered child list."""
        md = "1. Fruits\n   - Apples\n   - Bananas\n2. Vegetables"
        result = markdown_to_adf(md)
        top = result["content"][0]
        assert top["type"] == "orderedList"
        assert len(top["content"]) == 2
        fruits_item = top["content"][0]
        nested = fruits_item["content"][1]
        assert nested["type"] == "bulletList"
        assert len(nested["content"]) == 2

    def test_nested_list_three_levels(self) -> None:
        """Nesting recurses beyond a single level."""
        md = "- A\n  - B\n    - C"
        result = markdown_to_adf(md)
        level1 = result["content"][0]["content"][0]
        level2 = level1["content"][1]["content"][0]
        level3 = level2["content"][1]["content"][0]
        assert level3["content"][0]["content"][0]["text"] == "C"

    def test_nested_list_inconsistent_child_indent_stays_one_list(self) -> None:
        """Sibling children at inconsistent indent levels under the same
        parent (e.g. one line pasted/retyped at a different indent than
        the others -- a very plausible real-world mistake) must still
        produce one combined list, not fragment into a separate list node
        per distinct indent value. For an ordered list, fragmenting also
        means Jira restarts numbering at 1 for every fragment."""
        md = "- A\n    1. B\n  2. C\n  3. D"
        result = markdown_to_adf(md)
        item_a = result["content"][0]["content"][0]
        nested_lists = [n for n in item_a["content"] if n["type"] == "orderedList"]
        assert len(nested_lists) == 1
        texts = [
            item["content"][0]["content"][0]["text"]
            for item in nested_lists[0]["content"]
        ]
        assert texts == ["B", "C", "D"]

    def test_nested_list_inconsistent_indent_with_genuine_deeper_level(self) -> None:
        """Same indent-drift tolerance, but a genuinely deeper line (D,
        more indented than B/C) must still nest under its own parent (C)
        rather than being flattened into the merged list."""
        md = "- A\n    1. B\n  2. C\n      3. D"
        result = markdown_to_adf(md)
        item_a = result["content"][0]["content"][0]
        nested_lists = [n for n in item_a["content"] if n["type"] == "orderedList"]
        assert len(nested_lists) == 1
        b_item, c_item = nested_lists[0]["content"]
        assert b_item["content"][0]["content"][0]["text"] == "B"
        assert c_item["content"][0]["content"][0]["text"] == "C"
        d_list = c_item["content"][1]
        assert d_list["type"] == "orderedList"
        assert d_list["content"][0]["content"][0]["content"][0]["text"] == "D"

    def test_nested_list_tab_indent(self) -> None:
        """A tab is treated as four spaces of indent for nesting purposes."""
        md = "- A\n\t- B"
        result = markdown_to_adf(md)
        top_item = result["content"][0]["content"][0]
        nested = top_item["content"][1]
        assert nested["type"] == "bulletList"
        assert nested["content"][0]["content"][0]["content"][0]["text"] == "B"

    def test_nested_list_inside_panel_respects_container_bounds(self) -> None:
        """Lists inside container blocks stop at the container closing line."""
        md = ":::info\n- A\n  - B\n\n:::\n- C"
        result = markdown_to_adf(md)
        assert len(result["content"]) == 2
        panel, outside_list = result["content"]
        assert panel["type"] == "panel"
        assert len(panel["content"]) == 1
        inner_list = panel["content"][0]
        assert inner_list["type"] == "bulletList"
        assert len(inner_list["content"]) == 1
        item_a = inner_list["content"][0]
        assert item_a["content"][0]["content"][0]["text"] == "A"
        assert item_a["content"][1]["type"] == "bulletList"
        assert (
            item_a["content"][1]["content"][0]["content"][0]["content"][0]["text"]
            == "B"
        )
        assert outside_list["type"] == "bulletList"
        assert outside_list["content"][0]["content"][0]["content"][0]["text"] == "C"

    def test_nested_list_same_indent_mixed_types(self) -> None:
        """Switching list type at the same nested indent opens a new child list."""
        md = "- A\n  - B\n  1. C\n  - D\n\n1. E"
        result = markdown_to_adf(md)
        assert len(result["content"]) == 2
        top_bullet, top_ordered = result["content"]
        assert top_bullet["type"] == "bulletList"
        item_a = top_bullet["content"][0]
        child_lists = item_a["content"][1:]
        assert [c["type"] for c in child_lists] == [
            "bulletList",
            "orderedList",
            "bulletList",
        ]
        assert [
            c["content"][0]["content"][0]["content"][0]["text"] for c in child_lists
        ] == ["B", "C", "D"]
        assert top_ordered["type"] == "orderedList"
        assert top_ordered["content"][0]["content"][0]["content"][0]["text"] == "E"

    def test_deeply_nested_list_converts_without_recursion_error(self) -> None:
        """Deeply nested lists convert iteratively without hitting RecursionError."""
        md = "\n".join(f"{' ' * depth}- item {depth}" for depth in range(2000))
        result = markdown_to_adf(md)
        node = result["content"][0]
        depth = 0
        while True:
            item = node["content"][0]
            if len(item["content"]) == 1:
                break
            node = item["content"][1]
            depth += 1
        assert depth == 1999
        assert item["content"][0]["content"][0]["text"] == "item 1999"

    def test_task_list_checked(self):
        """- [x] items produce a taskList with taskItem state=DONE."""
        md = "- [x] done task"
        result = markdown_to_adf(md)
        tl = next(n for n in result["content"] if n["type"] == "taskList")
        assert len(tl["content"]) == 1
        item = tl["content"][0]
        assert item["type"] == "taskItem"
        assert item["attrs"]["state"] == "DONE"
        assert item["content"][0]["text"] == "done task"

    def test_task_list_unchecked(self):
        """- [ ] items produce a taskList with taskItem state=TODO."""
        md = "- [ ] pending task"
        result = markdown_to_adf(md)
        tl = next(n for n in result["content"] if n["type"] == "taskList")
        item = tl["content"][0]
        assert item["attrs"]["state"] == "TODO"

    def test_task_list_mixed(self):
        """Mixed checked/unchecked items in one taskList."""
        md = "- [x] done\n- [ ] todo\n- [X] also done"
        result = markdown_to_adf(md)
        tl = next(n for n in result["content"] if n["type"] == "taskList")
        assert len(tl["content"]) == 3
        assert tl["content"][0]["attrs"]["state"] == "DONE"
        assert tl["content"][1]["attrs"]["state"] == "TODO"
        assert tl["content"][2]["attrs"]["state"] == "DONE"

    def test_task_list_not_confused_with_bullet_list(self):
        """Regular - items without [ ] are still bulletList, not taskList."""
        md = "- regular item"
        result = markdown_to_adf(md)
        assert any(n["type"] == "bulletList" for n in result["content"])
        assert not any(n["type"] == "taskList" for n in result["content"])

    # -- Blockquote ---------------------------------------------------------

    def test_blockquote(self):
        """> text produces a blockquote wrapping a paragraph."""
        result = markdown_to_adf("> quoted text")
        bq = next(n for n in result["content"] if n["type"] == "blockquote")
        assert bq["content"][0]["type"] == "paragraph"

    # -- Horizontal rule ----------------------------------------------------

    @pytest.mark.parametrize(
        "md", ["---", "***", "___"], ids=["dashes", "stars", "underscores"]
    )
    def test_horizontal_rule(self, md: str):
        """Horizontal rule markers produce a rule node."""
        result = markdown_to_adf(md)
        rule_nodes = [n for n in result["content"] if n["type"] == "rule"]
        assert len(rule_nodes) >= 1

    # -- Expand/collapse block ----------------------------------------------

    def test_expand_with_title(self) -> None:
        """Expand block with title produces an expand node."""
        md = "{expand:Details}\n* bullet one\n* bullet two\n{expand}"
        result = markdown_to_adf(md)
        expand = next(n for n in result["content"] if n["type"] == "expand")
        assert expand["attrs"]["title"] == "Details"
        assert any(n["type"] == "bulletList" for n in expand["content"])

    def test_expand_without_title(self) -> None:
        """Expand block without a title uses an empty string."""
        md = "{expand}\nSome content\n{expand}"
        result = markdown_to_adf(md)
        expand = next(n for n in result["content"] if n["type"] == "expand")
        assert expand["attrs"]["title"] == ""
        assert any(n["type"] == "paragraph" for n in expand["content"])

    def test_expand_with_nested_formatting(self) -> None:
        """Expand block recursively parses inner markdown."""
        md = "{expand:Steps}\n## Heading\n1. First\n1. Second\n{expand}"
        result = markdown_to_adf(md)
        expand = next(n for n in result["content"] if n["type"] == "expand")
        inner_types = [n["type"] for n in expand["content"]]
        assert "heading" in inner_types
        assert "orderedList" in inner_types

    def test_expand_preserves_surrounding_content(self) -> None:
        """Content before and after expand block is preserved."""
        md = "Before\n{expand:Title}\nInside\n{expand}\nAfter"
        result = markdown_to_adf(md)
        types = [n["type"] for n in result["content"]]
        assert types == ["paragraph", "expand", "paragraph"]

    # -- Mixed formatting ---------------------------------------------------

    def test_mixed_formatting(self):
        """Bold and italic in the same line get correct marks per segment."""
        result = markdown_to_adf("**bold** and *italic*")
        para = result["content"][0]
        assert para["type"] == "paragraph"
        # Find bold
        bold = [
            n
            for n in para["content"]
            if n["type"] == "text"
            and any(m["type"] == "strong" for m in n.get("marks", []))
        ]
        # Find italic
        italic = [
            n
            for n in para["content"]
            if n["type"] == "text"
            and any(m["type"] == "em" for m in n.get("marks", []))
        ]
        assert len(bold) >= 1
        assert len(italic) >= 1
        assert bold[0]["text"] == "bold"
        assert italic[0]["text"] == "italic"

    # -- Tables -------------------------------------------------------------

    def test_table_basic(self):
        """Pipe-delimited table produces table > tableRow > tableHeader/tableCell."""
        md = "| Name | Age |\n|---|---|\n| Alice | 30 |\n| Bob | 25 |"
        result = markdown_to_adf(md)
        table = next(n for n in result["content"] if n["type"] == "table")
        rows = table["content"]
        assert len(rows) == 3  # header + 2 data rows

        # First row is header
        header_row = rows[0]
        assert header_row["type"] == "tableRow"
        assert all(c["type"] == "tableHeader" for c in header_row["content"])
        header_texts = [
            c["content"][0]["content"][0]["text"] for c in header_row["content"]
        ]
        assert header_texts == ["Name", "Age"]

        # Remaining rows are data cells
        for data_row in rows[1:]:
            assert data_row["type"] == "tableRow"
            assert all(c["type"] == "tableCell" for c in data_row["content"])

        # Verify data values
        data_texts = [c["content"][0]["content"][0]["text"] for c in rows[1]["content"]]
        assert data_texts == ["Alice", "30"]

    def test_keeps_dash_only_row(self):
        """A later dash-only row is data, not a second delimiter.

        A single "-" is a common way to write "not applicable", and dropping it
        removes a row of real content with nothing logged.
        """
        md = (
            "| Environment | Owner | Notes |\n"
            "|---|---|---|\n"
            "| prod | alice | migrated |\n"
            "| - | - | - |\n"
            "| dev | bob | migrated |"
        )
        rows = next(n for n in markdown_to_adf(md)["content"] if n["type"] == "table")[
            "content"
        ]
        assert len(rows) == 4  # header + 3 data rows
        texts = [
            [c["content"][0]["content"][0]["text"] for c in row["content"]]
            for row in rows
        ]
        assert texts[2] == ["-", "-", "-"]

    def test_keeps_empty_row(self):
        """An empty row after the delimiter is data, not another delimiter."""
        md = "| A | B |\n|---|---|\n| 1 | 2 |\n|  |  |\n| 3 | 4 |"
        rows = next(n for n in markdown_to_adf(md)["content"] if n["type"] == "table")[
            "content"
        ]
        texts = [
            [c["content"][0]["content"][0]["text"] for c in row["content"]]
            for row in rows
        ]
        assert texts == [["A", "B"], ["1", "2"], ["", ""], ["3", "4"]]

    def test_drops_delimiter_row(self):
        """Every delimiter spelling stays recognised at its own position."""
        for separator in ("|---|---|", "|:---|---:|", "|-|-|", "|:-:|:-:|"):
            md = f"| A | B |\n{separator}\n| 1 | 2 |"
            rows = next(
                n for n in markdown_to_adf(md)["content"] if n["type"] == "table"
            )["content"]
            assert len(rows) == 2, f"{separator} was not treated as a delimiter"
            texts = [
                [c["content"][0]["content"][0]["text"] for c in row["content"]]
                for row in rows
            ]
            assert texts == [["A", "B"], ["1", "2"]]

    @pytest.mark.parametrize(
        ("row", "expected"),
        [
            ("||x|", ["", "x"]),
            ("|x||", ["x", ""]),
            ("|||", ["", ""]),
            (r"|\||-|", ["|", "-"]),
            (r"|a\|b|-|", ["a|b", "-"]),
            (r"|a\\|b|", [r"a\\", "b"]),
        ],
    )
    def test_adf_roundtrip_table_cells(self, row: str, expected: list[str]) -> None:
        result = markdown_to_adf(f"|a|b|\n|-|-|\n{row}")
        header, data = result["content"][0]["content"]
        assert len(header["content"]) == len(data["content"]) == 2
        assert [
            c["content"][0]["content"][0]["text"] for c in data["content"]
        ] == expected

    def test_table_with_inline_formatting(self):
        """Table cells preserve inline formatting (bold, code)."""
        md = "| Feature | Status |\n|---|---|\n| **Auth** | `done` |"
        result = markdown_to_adf(md)
        table = next(n for n in result["content"] if n["type"] == "table")
        data_row = table["content"][1]  # skip header

        # First cell should have bold
        first_cell_content = data_row["content"][0]["content"][0]["content"]
        bold_nodes = [
            n
            for n in first_cell_content
            if any(m["type"] == "strong" for m in n.get("marks", []))
        ]
        assert len(bold_nodes) == 1
        assert bold_nodes[0]["text"] == "Auth"

        # Second cell should have code
        second_cell_content = data_row["content"][1]["content"][0]["content"]
        code_nodes = [
            n
            for n in second_cell_content
            if any(m["type"] == "code" for m in n.get("marks", []))
        ]
        assert len(code_nodes) == 1
        assert code_nodes[0]["text"] == "done"

    def test_table_attrs(self):
        """Table node has required ADF attrs (isNumberColumnEnabled, layout)."""
        md = "| A |\n|---|\n| B |"
        result = markdown_to_adf(md)
        table = next(n for n in result["content"] if n["type"] == "table")
        assert table["attrs"]["isNumberColumnEnabled"] is False
        assert table["attrs"]["layout"] == "default"

    def test_table_alignment_separator(self):
        """Alignment separators (:---|:---:|---:) are skipped correctly."""
        md = "| Left | Center | Right |\n|:---|:---:|---:|\n| a | b | c |"
        result = markdown_to_adf(md)
        table = next(n for n in result["content"] if n["type"] == "table")
        # Should have 2 rows: header + 1 data (separator skipped)
        assert len(table["content"]) == 2

    # -- Roundtrip ----------------------------------------------------------

    def test_roundtrip(self):
        """markdown_to_adf → adf_to_text preserves the original words."""
        original = "Hello world with **bold** and *italic* text"
        adf = markdown_to_adf(original)
        text_back = adf_to_text(adf) or ""
        for word in ["Hello", "world", "bold", "italic", "text"]:
            assert word in text_back


class TestAdfMediaPreservation:
    """Tests for preserving existing media nodes during description rewrites."""

    def test_extract_top_level_media_nodes(self):
        """Media blocks are extracted from the document root."""
        media_single = {
            "type": "mediaSingle",
            "attrs": {"layout": "center"},
            "content": [
                {
                    "type": "media",
                    "attrs": {
                        "id": "video-123",
                        "type": "file",
                        "collection": "",
                    },
                }
            ],
        }
        adf = {
            "version": 1,
            "type": "doc",
            "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": "Intro"}]},
                media_single,
            ],
        }

        extracted = extract_top_level_media_nodes(adf)

        assert extracted == [media_single]

    def test_merge_adf_with_preserved_media_appends_media_blocks(self):
        """Existing media blocks are preserved in the outgoing ADF document."""
        media_single = {
            "type": "mediaSingle",
            "attrs": {"layout": "center"},
            "content": [
                {
                    "type": "media",
                    "attrs": {
                        "id": "video-123",
                        "type": "file",
                        "collection": "",
                    },
                }
            ],
        }
        source_adf = {
            "version": 1,
            "type": "doc",
            "content": [
                {"type": "paragraph", "content": [{"type": "text", "text": "Old"}]},
                media_single,
            ],
        }
        target_adf = markdown_to_adf("Updated text")

        merged = merge_adf_with_preserved_media(target_adf, source_adf)

        assert merged["content"][-1] == media_single
        assert merged["content"][0]["type"] == "paragraph"

    def test_merge_adf_with_preserved_media_skips_duplicates(self):
        """Media nodes already present in the target are not duplicated."""
        media_single = {
            "type": "mediaSingle",
            "attrs": {"layout": "center"},
            "content": [
                {
                    "type": "media",
                    "attrs": {
                        "id": "video-123",
                        "type": "file",
                        "collection": "",
                    },
                }
            ],
        }
        target_adf = {
            "version": 1,
            "type": "doc",
            "content": [media_single],
        }
        source_adf = {
            "version": 1,
            "type": "doc",
            "content": [media_single],
        }

        merged = merge_adf_with_preserved_media(target_adf, source_adf)

        assert merged["content"] == [media_single]


class TestMarkdownToAdfPanels:
    """Tests for panel node support in markdown_to_adf."""

    def _assert_valid_adf(self, result: dict[str, Any]) -> None:
        """Helper: assert the result is a valid ADF document."""
        assert result["version"] == 1
        assert result["type"] == "doc"
        assert isinstance(result["content"], list)

    @pytest.mark.parametrize(
        "panel_type",
        ["note", "info", "warning", "success", "error"],
        ids=["note", "info", "warning", "success", "error"],
    )
    def test_all_valid_panel_types(self, panel_type: str) -> None:
        """All five valid panel types produce a panel node."""
        result = markdown_to_adf(f":::{panel_type}\ntext\n:::")
        self._assert_valid_adf(result)
        assert result["content"][0]["type"] == "panel"
        assert result["content"][0]["attrs"]["panelType"] == panel_type

    def test_panel_content_is_paragraph(self) -> None:
        """Panel body text becomes a paragraph node inside the panel."""
        result = markdown_to_adf(":::note\nThis is a note.\n:::")
        panel = result["content"][0]
        assert panel["type"] == "panel"
        assert panel["content"][0]["type"] == "paragraph"

    def test_panel_with_nested_heading_and_list(self) -> None:
        """Panel content supports nested headings and bullet lists."""
        result = markdown_to_adf(":::info\n## Title\n- item 1\n- item 2\n:::")
        panel = result["content"][0]
        assert panel["type"] == "panel"
        assert panel["attrs"]["panelType"] == "info"
        inner_types = [n["type"] for n in panel["content"]]
        assert "heading" in inner_types
        assert "bulletList" in inner_types

    def test_invalid_panel_type_falls_through_as_paragraph(self) -> None:
        """Unknown panel type (:::custom) is not converted to a panel node."""
        result = markdown_to_adf(":::custom\nsome text\n:::")
        types = [n["type"] for n in result["content"]]
        assert "panel" not in types

    def test_panel_mixed_with_other_content(self) -> None:
        """Panel can appear alongside headings and lists in a document."""
        result = markdown_to_adf("## Heading\n\n:::note\nA note.\n:::\n\n- list item")
        types = [n["type"] for n in result["content"]]
        assert types == ["heading", "panel", "bulletList"]


class TestMarkdownToAdfStatus:
    """Tests for inline status lozenge support in markdown_to_adf."""

    def _inline_nodes(self, markdown: str) -> list[dict[str, Any]]:
        """Helper: return the inline nodes of the first paragraph."""
        result = markdown_to_adf(markdown)
        return result["content"][0]["content"]

    @pytest.mark.parametrize(
        "color",
        ["neutral", "purple", "blue", "red", "yellow", "green"],
    )
    def test_all_valid_colors(self, color: str) -> None:
        """Every supported color is passed through to the status node."""
        nodes = self._inline_nodes(f"{{status:color={color}|title=Done}}")
        assert nodes[0]["type"] == "status"
        assert nodes[0]["attrs"] == {"text": "Done", "color": color, "style": ""}

    def test_color_is_optional(self) -> None:
        """Omitting color defaults to neutral."""
        nodes = self._inline_nodes("{status:title=In Progress}")
        assert nodes[0]["type"] == "status"
        assert nodes[0]["attrs"]["color"] == "neutral"
        assert nodes[0]["attrs"]["text"] == "In Progress"

    def test_unknown_color_becomes_neutral(self) -> None:
        """An unrecognized color does not produce an invalid ADF node."""
        nodes = self._inline_nodes("{status:color=chartreuse|title=Blocked}")
        assert nodes[0]["attrs"]["color"] == "neutral"
        assert nodes[0]["attrs"]["text"] == "Blocked"

    def test_color_is_case_insensitive(self) -> None:
        """Color matching is not case sensitive."""
        nodes = self._inline_nodes("{status:color=GREEN|title=Done}")
        assert nodes[0]["attrs"]["color"] == "green"

    def test_status_alongside_surrounding_text(self) -> None:
        """Text before and after a lozenge is preserved."""
        nodes = self._inline_nodes("Ticket is {status:color=green|title=Done} now")
        assert [n["type"] for n in nodes] == ["text", "status", "text"]
        assert nodes[0]["text"] == "Ticket is "
        assert nodes[2]["text"] == " now"

    def test_multiple_statuses_in_one_line(self) -> None:
        """Several lozenges can appear in the same paragraph."""
        nodes = self._inline_nodes(
            "{status:color=red|title=Blocked} then {status:color=green|title=Done}"
        )
        statuses = [n for n in nodes if n["type"] == "status"]
        assert [s["attrs"]["text"] for s in statuses] == ["Blocked", "Done"]
        assert [s["attrs"]["color"] for s in statuses] == ["red", "green"]

    def test_status_with_inline_formatting(self) -> None:
        """Lozenges coexist with bold and inline code."""
        nodes = self._inline_nodes("**bold** {status:color=blue|title=Review} `code`")
        types = [n["type"] for n in nodes]
        assert "status" in types
        assert any(n.get("marks") == [{"type": "strong"}] for n in nodes)
        assert any(n.get("marks") == [{"type": "code"}] for n in nodes)

    def test_backticked_status_stays_literal(self) -> None:
        """A lozenge inside inline code is not converted."""
        nodes = self._inline_nodes("`{status:color=red|title=Blocked}`")
        assert [n["type"] for n in nodes] == ["text"]
        assert nodes[0]["marks"] == [{"type": "code"}]
        assert nodes[0]["text"] == "{status:color=red|title=Blocked}"

    def test_malformed_status_is_left_as_text(self) -> None:
        """A lozenge missing its title is not converted."""
        nodes = self._inline_nodes("{status:color=red}")
        assert all(n["type"] != "status" for n in nodes)

    def test_status_in_list_item(self) -> None:
        """Lozenges work inside list items, not just paragraphs."""
        result = markdown_to_adf("- item {status:color=yellow|title=WIP}")
        item = result["content"][0]["content"][0]
        inline = item["content"][0]["content"]
        assert any(n["type"] == "status" for n in inline)

    def test_round_trip_through_adf_to_text(self) -> None:
        """A written lozenge is readable again via the ADF read path."""
        adf = markdown_to_adf("Rollout is {status:color=green|title=Done} today")
        text = adf_to_text(adf)
        assert "[Done]" in text
        assert "Rollout is" in text


class TestMarkdownToJiraDispatch:
    """Tests for _markdown_to_jira Cloud/Server dispatch."""

    @pytest.fixture
    def cloud_client(self):
        """Create a mock JiraClient configured for Cloud."""
        with patch("atlassian.Jira"):
            from mcp_atlassian.jira.client import JiraClient

            client = MagicMock(spec=JiraClient)
            client.config = MagicMock()
            client.config.is_cloud = True
            client.preprocessor = MagicMock()
            # Bind the real method to the mock
            client._markdown_to_jira = JiraClient._markdown_to_jira.__get__(
                client, JiraClient
            )
            return client

    @pytest.fixture
    def server_client(self):
        """Create a mock JiraClient configured for Server/DC."""
        with patch("atlassian.Jira"):
            from mcp_atlassian.jira.client import JiraClient

            client = MagicMock(spec=JiraClient)
            client.config = MagicMock()
            client.config.is_cloud = False
            client.preprocessor = MagicMock()
            client.preprocessor.markdown_to_jira.return_value = "wiki markup"
            client._markdown_to_jira = JiraClient._markdown_to_jira.__get__(
                client, JiraClient
            )
            return client

    def test_server_returns_string(self, server_client):
        """Server/DC path returns a string (wiki markup)."""
        result = server_client._markdown_to_jira("# Hello")
        assert isinstance(result, str)

    def test_cloud_returns_adf_dict(self, cloud_client):
        """Cloud path returns an ADF dict with version/type/content."""
        result = cloud_client._markdown_to_jira("# Hello")
        assert isinstance(result, dict)
        assert result["version"] == 1
        assert result["type"] == "doc"
        assert isinstance(result["content"], list)

    def test_cloud_empty(self, cloud_client):
        """Cloud path with empty string returns an ADF dict."""
        result = cloud_client._markdown_to_jira("")
        assert isinstance(result, dict)
        assert result["version"] == 1
        assert result["type"] == "doc"

    def test_server_empty(self, server_client):
        """Server/DC path with empty string returns empty string."""
        result = server_client._markdown_to_jira("")
        assert result == ""


# --- Linear-time inline scan, explicit stacks -----------------------------

#: The inline regex ``_parse_inline_formatting`` used before its scanner,
#: with the link alternative rewritten alongside the scanner's title support
#: to split a link's optional title off its href. A link whose body is not
#: an href and title keeps the whole body as its href (``link_raw``).
_STOCK_INLINE_RE = re.compile(
    r"\[~accountid:(?P<wiki_mention_id>[^\]]+)\]"
    r"|@\[(?P<display_mention_text>[^\]]+)\]"
    r"\(accountid:(?P<display_mention_id>[^)]+)\)"
    r"|`(?P<code_inner>[^`]+)`"
    r"|\{status:(?:color=(?P<status_color>\w+)\|)?"
    r"title=(?P<status_title>[^}]+)\}"
    r"|\*\*(?P<bold_inner>.+?)\*\*"
    r"|~~(?P<strike_inner>.+?)~~"
    r"|\[(?P<link_text>[^\]]+)\]\("
    r"(?:(?P<link_href>[^)\s]+(?:\s+[^)\s\"'(][^)\s]*)*)"
    r"(?:\s+(?P<link_title>\"[^\"]*\"|'[^']*'|\([^)]*\)))?\s*\)"
    r"|(?P<link_raw>[^)]+)\))"
    r"|(?<!\*)\*(?!\*)(?P<italic_inner>.+?)(?<!\*)\*(?!\*)"
)

_INLINE_TOKENS = [
    *"[]()`{}*~@|\n aé_\"'",
    "[~accountid:",
    "(accountid:",
    "{status:",
    "color=",
    "title=",
    "**",
    "~~",
    "@[",
]


def _stock_groups(m: re.Match[str]) -> dict[str, str]:
    """The set groups of a stock match, named as the scanner names them."""
    groups = {k: v for k, v in m.groupdict().items() if v is not None}
    if "link_raw" in groups:
        groups["link_href"] = groups.pop("link_raw")
    if "link_title" in groups:
        groups["link_title"] = groups["link_title"][1:-1]
    return groups


def test_inline_matches_like_stock_regex() -> None:
    import random

    from src.mcp_atlassian.models.jira.adf import _inline_matches

    rng = random.Random(0)
    for _ in range(30000):
        text = "".join(rng.choice(_INLINE_TOKENS) for _ in range(rng.randint(0, 24)))
        stock = [(m.span(), _stock_groups(m)) for m in _STOCK_INLINE_RE.finditer(text)]
        scanned = [
            ((m.start, m.end), {k: v for k, v in m.groups.items() if v is not None})
            for m in _inline_matches(text)
        ]
        assert scanned == stock, text


def _recursive_adf_to_text(node: Any) -> str | None:
    """The recursive ``adf_to_text`` for text, hardBreak and codeBlock nodes."""
    if node is None or isinstance(node, str):
        return node
    if isinstance(node, list):
        texts = [text for item in node if (text := _recursive_adf_to_text(item))]
        return "\n".join(texts) if texts else None
    if node.get("type") == "text":
        return node.get("text", "")
    if node.get("type") == "hardBreak":
        return "\n"
    if node.get("type") == "codeBlock":
        code = _recursive_adf_to_text(node.get("content", [])) or ""
        return f"```\n{code}\n```"
    content = node.get("content")
    return _recursive_adf_to_text(content) if content else None


def test_adf_to_text_joins_like_recursive_walk() -> None:
    import random

    rng = random.Random(0)

    def tree(depth: int) -> Any:
        roll = rng.random()
        if depth == 0 or roll < 0.3:
            return rng.choice(
                [
                    {"type": "text", "text": rng.choice(["", "a", "\n"])},
                    {"type": "hardBreak"},
                    {"type": "paragraph"},
                    rng.choice(["", "s", None]),
                ]
            )
        if roll < 0.55:
            return [tree(depth - 1) for _ in range(rng.randint(0, 4))]
        if roll < 0.7:
            return {"type": "codeBlock", "content": tree(depth - 1)}
        return {"type": "paragraph", "content": tree(depth - 1)}

    for _ in range(20000):
        node = tree(rng.randint(0, 6))
        assert adf_to_text(node) == _recursive_adf_to_text(node), node


def test_deeply_nested_adf_converts_to_text() -> None:
    node: dict[str, Any] = {"type": "text", "text": "deep"}
    for _ in range(5000):
        node = {
            "type": "bulletList",
            "content": [{"type": "listItem", "content": [node]}],
        }
    assert adf_to_text({"type": "doc", "version": 1, "content": [node]}) == "deep"


def test_deeply_nested_adf_falls_back_to_text_in_markdown() -> None:
    node: dict[str, Any] = {"type": "text", "text": "deep"}
    for _ in range(5000):
        node = {"type": "blockquote", "content": [node]}
    doc = {"type": "doc", "version": 1, "content": [node]}
    assert adf_to_markdown(doc) == "deep"


def test_malformed_node_type_falls_back_to_text_in_markdown() -> None:
    node = {"type": {"a": 1}, "content": [{"type": "text", "text": "x"}]}
    assert adf_to_markdown(node) == "x"
    assert adf_to_markdown({"type": "doc", "content": [node]}) == "x"


def test_adf_to_text_keeps_little_memory_on_deep_branching_lists() -> None:
    import tracemalloc

    node: dict[str, Any] = {"type": "text", "text": "a" * 32}
    for _ in range(1000):
        paragraph = {
            "type": "paragraph",
            "content": [{"type": "text", "text": "b" * 32}],
        }
        node = {
            "type": "bulletList",
            "content": [{"type": "listItem", "content": [paragraph, node]}],
        }
    tracemalloc.start()
    try:
        text = adf_to_text({"type": "doc", "content": [node]})
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert text is not None and len(text) == 1001 * 33 - 1
    # The text is 33 KB; keeping every level's text took 16 MiB.
    assert peak < 2 * 1024 * 1024


def test_nested_expands_and_panels_close_at_the_first_closing_line() -> None:
    md = "\n".join(
        [
            "{expand:outer}",
            ":::info",
            "{expand:inner}",
            "a",
            "{expand}",
            "b",
            ":::",
            "{expand}",
            "{expand}",
        ]
    )
    content = markdown_to_adf(md)["content"]
    # The outer expand ends at the first "{expand}" line; the panel and the
    # inner expand inside it end there with it.
    outer, *rest = content
    panel = outer["content"][0]
    inner = panel["content"][0]
    assert (outer["attrs"], panel["attrs"], inner["attrs"]) == (
        {"title": "outer"},
        {"panelType": "info"},
        {"title": "inner"},
    )
    assert len(outer["content"]) == len(panel["content"]) == 1
    assert inner["content"] == [
        {"type": "paragraph", "content": [{"type": "text", "text": "a"}]}
    ]
    # A lone "{expand}" line opens an untitled expand.
    assert rest == [
        {"type": "paragraph", "content": [{"type": "text", "text": "b"}]},
        {"type": "paragraph", "content": [{"type": "text", "text": ":::"}]},
        {
            "type": "expand",
            "attrs": {"title": ""},
            "content": [{"type": "paragraph", "content": []}],
        },
    ]


def test_empty_and_unclosed_containers_hold_an_empty_paragraph() -> None:
    empty = [{"type": "paragraph", "content": []}]
    assert markdown_to_adf("{expand:x}\n{expand}")["content"][0]["content"] == empty
    assert markdown_to_adf("{expand:x}")["content"][0]["content"] == empty
    assert markdown_to_adf(":::note\n\n\n:::")["content"][0]["content"] == empty


def test_deeply_nested_expands_convert() -> None:
    md = "{expand:x}\n" * 3000 + "a\n" + "{expand}\n" * 3000
    node = markdown_to_adf(md)["content"][0]
    depth = 0
    while node["type"] == "expand":
        node = node["content"][-1]
        depth += 1
    assert depth == 3000
    assert node["content"][0]["text"] == "a"


@pytest.mark.parametrize(
    ("node", "expected"),
    [
        ({"type": []}, None),
        ({"type": {"a": 1}, "content": [{"type": "text", "text": "x"}]}, "x"),
        (
            [[{"type": "text", "text": 42}], {"type": "mention", "attrs": None}],
            TypeError,
        ),
        (
            [{"type": "mention", "attrs": None}, [{"type": "text", "text": 42}]],
            AttributeError,
        ),
    ],
)
def test_adf_to_text_keeps_results_and_errors_on_malformed_nodes(
    node: Any, expected: Any
) -> None:
    # The recursive walk returned these, or raised these error types.
    if isinstance(expected, type) and issubclass(expected, Exception):
        with pytest.raises(expected):
            adf_to_text(node)
    else:
        assert adf_to_text(node) == expected
