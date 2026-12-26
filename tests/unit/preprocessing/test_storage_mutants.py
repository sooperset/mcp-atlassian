"""Check Markdown parsing and the XHTML sent to Confluence."""

import re
import xml.etree.ElementTree as ET
from unittest.mock import patch

import markdown  # type: ignore[import-untyped]
import pytest
from markdown.extensions.tables import TableProcessor  # type: ignore[import-untyped]
from markdown.preprocessors import Preprocessor  # type: ignore[import-untyped]

from mcp_atlassian.preprocessing import confluence


def test_opt_out_keeps_the_exact_text_after_each_checkbox() -> None:
    converter = confluence.ConfluencePreprocessor("https://example.invalid/wiki")
    storage = converter.markdown_to_confluence_storage(
        "- [ ] Review\n- [x] Ship", apply_task_lists=False
    )
    items = ET.fromstring(storage).findall(".//li")
    assert ["".join(item.itertext()) for item in items] == ["[ ] Review", "[x] Ship"]


def test_table_layout_produces_valid_xml_and_preserves_other_attributes() -> None:
    storage = confluence.ConfluencePreprocessor._apply_table_layout(
        '<table id="costs" data-layout="default"><tr/></table>', "wide"
    )
    assert ET.fromstring(storage).attrib == {
        "id": "costs",
        "data-layout": "wide",
        "data-table-width": "960",
    }


def test_closed_link_at_exact_scan_limit_keeps_title_and_trailing_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = '(/guide "Help")'
    monkeypatch.setattr(confluence, "_TEXT_WORK_PER_CHAR", 0)
    monkeypatch.setattr(confluence, "_TEXT_WORK_FLOOR", len(target))
    result = confluence.markdown_to_html(f"[Read]{target} first")
    assert result == '<p><a href="/guide" title="Help">Read</a> first</p>'


def test_quoted_link_works_without_the_optional_inline_work_limit() -> None:
    converter = markdown.Markdown()
    confluence._use_linear_link_scans(converter, confluence._TextWork())
    result = converter.convert('[Read](/guide "Help")')
    assert '<a href="/guide" title="Help">Read</a>' in result


def test_unpaired_delimiter_preserves_following_words() -> None:
    assert confluence.markdown_to_html("about ~5 days") == "<p>about ~5 days</p>"


def test_blank_first_line_does_not_hide_excessive_nesting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(confluence, "_MAX_NESTING_MARKERS", 1)
    result = confluence.markdown_to_html("\n- - **keep**\n\n# Next")
    assert "- - **keep**" in result
    assert "<h1>Next</h1>" in result


def test_missing_markdown_module_raises_a_conversion_error() -> None:
    with (
        patch("importlib.util.find_spec", return_value=None),
        pytest.raises(RuntimeError, match=r"md2conf\.markdown is not importable"),
    ):
        confluence.markdown_to_html("text")


def test_reused_blocks_can_be_parsed_again_in_order() -> None:
    converter = markdown.Markdown()
    confluence._linear_parse_blocks(converter)
    blocks = ["First", "Second"]
    for _ in range(2):
        root = ET.Element("div")
        converter.parser.parseBlocks(root, blocks)
        assert [p.text for p in root] == ["First", "Second"]


def test_block_count_tracks_consumed_and_reinserted_paragraphs() -> None:
    blocks = confluence._DequeBlocks(["First", "Second"])
    assert blocks.pop(0) == "First"
    assert len(blocks) == 1
    blocks.insert(0, "Rest")
    assert len(blocks) == 2


def test_heading_offsets_are_relative_to_the_original_block() -> None:
    cuts = confluence._HeadingCuts()
    first, second = "# First\n", "# Second\n"
    block = first + second + "Body"
    rest = block[len(first) :]
    body = rest[len(second) :]
    cuts.add(block, len(first), rest)
    cuts.add(rest, len(second), body)
    assert cuts.start(body) == block.index("Body")


def test_suffix_search_prefers_new_start_over_cached_later_heading() -> None:
    search = confluence._SuffixSearch(re.compile(r"^Title|Appendix"))
    first = search.search("prefix Title Appendix")
    assert first and first.group() == "Appendix"
    suffix = search.search("Title Appendix")
    assert suffix and suffix.group() == "Title"


def test_tag_end_skips_quoted_greater_than_and_multiple_attributes() -> None:
    opening = '<div title="a > b" class="wide">'
    text = opening + "body</div>"
    assert confluence._TagEnds().check_for_whole_start_tag(text, 0) == len(opening)


def test_custom_table_processor_can_disable_table_parsing() -> None:
    class NoTables(TableProcessor):
        def test(self, parent: ET.Element, block: str) -> bool:
            return False

    converter = markdown.Markdown()
    processor = NoTables(converter.parser, config={})
    converter.parser.blockprocessors.register(processor, "table", 75)
    confluence._linear_block_retests(converter)
    text = "| Key |\n| --- |\n| A |"
    assert converter.convert(text) == f"<p>{text}</p>"


def test_custom_html_preprocessor_can_rewrite_raw_html() -> None:
    class PlainText(Preprocessor):
        def run(self, lines: list[str]) -> list[str]:
            return ["Rewritten"]

    converter = markdown.Markdown()
    converter.preprocessors.register(PlainText(converter), "html_block", 20)
    confluence._linear_start_tags(converter)
    assert converter.convert("<div>raw</div>") == "<p>Rewritten</p>"


def test_footnote_match_ends_before_unclosed_references() -> None:
    converter = markdown.Markdown(extensions=["footnotes"])
    confluence._end_footnote_scans(converter)
    reference = converter.inlinePatterns["footnote"].compiled_re
    (match,) = reference.finditer("[^one] [^unclosed")
    assert match.group(1) == "one"
    assert match.endpos == len("[^one]")


def test_nesting_limit_applies_after_other_low_priority_preprocessors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class InsertList(Preprocessor):
        def run(self, lines: list[str]) -> list[str]:
            return ["- - **raw**"]

    monkeypatch.setattr(confluence, "_MAX_NESTING_MARKERS", 1)
    converter = markdown.Markdown()
    converter.preprocessors.register(InsertList(converter), "insert_list", 1)
    confluence._limit_nesting(converter)
    assert "- - **raw**" in converter.convert("placeholder")
