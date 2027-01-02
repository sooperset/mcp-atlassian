"""Check the Markdown converter built on md2conf's public classes."""

import re
import threading
import xml.etree.ElementTree as ET
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import markdown as python_markdown  # type: ignore[import-untyped]
import pytest
from markdown.treeprocessors import Treeprocessor  # type: ignore[import-untyped]

from mcp_atlassian.preprocessing import confluence


@pytest.fixture
def preprocessor() -> confluence.ConfluencePreprocessor:
    return confluence.ConfluencePreprocessor("https://example.invalid/wiki")


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        ("**Note:**text", "<p><strong>Note:</strong>text</p>"),
        ("**100%**sure", "<p><strong>100%</strong>sure</p>"),
        ("**注意：**内容", "<p><strong>注意：</strong>内容</p>"),
        ("***all***", "<p><strong><em>all</em></strong></p>"),
    ],
)
def test_emphasis_parses_as_before_md2conf_067(markdown: str, expected: str) -> None:
    assert confluence.markdown_to_html(markdown) == expected


def test_mixed_emphasis_matches_python_markdown() -> None:
    # Nested emphasis is rendered differently across supported
    # Python-Markdown versions.
    source = "*a* _a_ **a** ***a*** a_b_c **a*b*c** __a__ *a **b** c*"
    assert confluence.markdown_to_html(source) == python_markdown.markdown(source)


def test_bold_words_beside_an_unpaired_tilde_keep_their_formatting() -> None:
    # Before Python-Markdown 3.11, emphasis in the delimiter processor made
    # this paragraph run out of work and come back as plain source text.
    result = confluence.markdown_to_html("**b** about ~5 days " * 200)
    assert result.count("<strong>b</strong>") == 200


def _run_after_block_parsing(
    monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]
) -> None:
    """Call ``action`` once each converter holds its document's definitions."""

    class Hook(Treeprocessor):  # type: ignore[misc]
        def run(self, root: ET.Element) -> None:
            action()

    original = confluence._limit_nesting

    def install(converter: Any) -> None:
        original(converter)
        converter.treeprocessors.register(Hook(converter), "test_hook", 100)

    monkeypatch.setattr(confluence, "_limit_nesting", install)


def _document(name: str) -> str:
    return f"[x] n[^1]\n\n[x]: /{name}\n\n[^1]: {name} note"


def test_definitions_do_not_carry_over_to_the_next_document() -> None:
    confluence.markdown_to_html(_document("alpha"))
    assert confluence.markdown_to_html("[x] n[^1]") == "<p>[x] n[^1]</p>"


def test_overlapping_conversions_keep_their_own_definitions(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    both_parsed = threading.Barrier(2, timeout=30)

    def wait_for_both() -> None:
        both_parsed.wait()

    _run_after_block_parsing(monkeypatch, wait_for_both)

    with ThreadPoolExecutor(max_workers=2) as pool:
        alpha, beta = pool.map(
            confluence.markdown_to_html, [_document("alpha"), _document("beta")]
        )

    assert 'href="/alpha"' in alpha and "alpha note" in alpha and "beta" not in alpha
    assert 'href="/beta"' in beta and "beta note" in beta and "alpha" not in beta


def test_failed_conversion_leaves_nothing_for_the_next(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail() -> None:
        raise RuntimeError("conversion failed")

    with monkeypatch.context() as patched:
        _run_after_block_parsing(patched, fail)
        with pytest.raises(RuntimeError, match="conversion failed"):
            confluence.markdown_to_html(_document("stale"))

    result = confluence.markdown_to_html("[x] n[^1]\n\n[^1]: fresh note")
    assert "[x]" in result and "fresh note" in result
    assert "stale" not in result


@pytest.mark.parametrize(
    ("markdown", "items"),
    [
        ("- " * 64 + "a", 64),
        ("- " * 65 + "a", 0),
        ("".join("    " * i + "- a\n" for i in range(65)), 65),
        ("".join("    " * i + "- a\n" for i in range(66)), 0),
    ],
    ids=["64-markers", "65-markers", "256-spaces", "260-spaces"],
)
def test_nesting_limit_boundaries(markdown: str, items: int) -> None:
    result = confluence.markdown_to_html(markdown)
    assert result.count("<li>") == items
    assert result.startswith("<ul>" if items else "<p>- ")


def test_large_sibling_list_keeps_every_item_in_order(
    preprocessor: confluence.ConfluencePreprocessor,
) -> None:
    markdown = "".join(f"- item {i}\n" for i in range(5000))
    storage = preprocessor.markdown_to_confluence_storage(markdown)
    assert re.findall(r"<li><p>item (\d+)</p></li>", storage) == list(
        map(str, range(5000))
    )


@pytest.mark.parametrize(
    ("markdown", "expected"),
    [
        ("<div><line-number></line-number>a</div>", "<div>a</div>"),
        (
            "<div><i>a</i><line-number></line-number>b"
            "<line-number></line-number>c</div>",
            "<div><i>a</i>bc</div>",
        ),
    ],
    ids=["first-child", "after-sibling"],
)
def test_removed_elements_leave_their_text(
    preprocessor: confluence.ConfluencePreprocessor, markdown: str, expected: str
) -> None:
    assert preprocessor.markdown_to_confluence_storage(markdown) == expected


@pytest.mark.parametrize(
    ("heading", "anchor"),
    [
        ("A & B", "a-b"),
        ("C++ & C# (v2.0)", "c-c-v20"),
        ("हिन्दी शीर्षक", "हनद-शरषक"),
        ("A *&* B", "a-b"),
        ("A & B {#my-id}", "my-id"),
        ("A *&* B {#a--b}", "a--b"),
    ],
)
def test_heading_links_keep_their_targets(
    preprocessor: confluence.ConfluencePreprocessor, heading: str, anchor: str
) -> None:
    storage = preprocessor.markdown_to_confluence_storage(
        f"## {heading}\n\n[go](#{anchor})", enable_heading_anchors=True
    )
    assert f'<ac:parameter ac:name="">{anchor}</ac:parameter>' in storage
    assert f'ac:anchor="{anchor}"' in storage
