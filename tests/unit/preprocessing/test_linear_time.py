"""Conversions finish quickly on inputs built to make regexes backtrack.

Each case is one input that took seconds or longer before the fix. A case
must finish inside a short wall-clock budget; golden-output cases pin the
conversions that the rewritten patterns must keep unchanged.
"""

import multiprocessing
import re
import time
import tracemalloc
from collections.abc import Callable
from functools import partial
from typing import Any

import pytest
from bs4 import BeautifulSoup

from mcp_atlassian.preprocessing.base import (
    BasePreprocessor,
    _contains_html_tag,
    _restore_blocks,
    _restore_code_macro_blocks,
)
from mcp_atlassian.preprocessing.jira import JiraPreprocessor
from tests.utils.timing import budget

#: The slowest input takes about 1 s on a fast machine and 2 s on a hosted
#: macOS Intel runner.
BUDGET_SECONDS = 4.0

#: A coverage tracer slows pure-Python scans several times over, and CI runs
#: the suite under one. The inputs here took far longer than this before the
#: fix, so the wider budget still catches a return to the old behavior.
TRACED_BUDGET_FACTOR = 10


_CODE_MACRO = (
    '<ac:structured-macro ac:name="code"><ac:plain-text-body>'
    "<![CDATA[x]]></ac:plain-text-body></ac:structured-macro>"
)


def _timed(call: Callable[[], Any], seconds: float = BUDGET_SECONDS) -> Any:
    """Measure only the conversion in the child, excluding startup and IPC."""
    limit = budget(seconds, TRACED_BUDGET_FACTOR)
    start = time.perf_counter()
    result = call()
    elapsed = time.perf_counter() - start
    assert elapsed < limit, f"conversion took {elapsed:.3f} s (limit {limit} s)"
    return result


def _finishes_in_budget(
    run_conversion: Callable[..., Any],
    call: Callable[..., Any],
    *args: object,
    seconds: float = BUDGET_SECONDS,
    **kwargs: object,
) -> Any:
    # The parent can terminate even a regex that never releases the GIL.
    return run_conversion(_timed, partial(call, *args, **kwargs), seconds, timeout=60)


def _timed_soup(call: Callable[..., Any], html: str) -> tuple[Any, str]:
    """Keep parsing and serialization outside the budget for in-place edits."""
    soup = BeautifulSoup(html, "html.parser")
    result = _timed(partial(call, soup))
    return result, str(soup)


@pytest.fixture
def jira() -> JiraPreprocessor:
    return JiraPreprocessor(base_url="https://jira.example.invalid")


@pytest.fixture
def base() -> BasePreprocessor:
    return BasePreprocessor(base_url="https://example.invalid/wiki")


# --- Jira wiki markup -> Markdown (clean_jira_text) -----------------------

CLEAN_JIRA_TEXT_INPUTS = {
    "unterminated_smart_links": "[|" * 2000,
    "open_brackets": "[" * 20000,
    "unterminated_wiki_links": "[a|" * 10000,
    "brackets_before_link_targets": "[" * 10000 + "](x)" * 10000,
    "unterminated_wiki_link_targets": "[" * 10000 + "|" + "a" * 10000,
    "unterminated_inline_code_after_brace": "{{a}" * 10000,
    "unterminated_mentions": "[~accountid:" * 5000,
    "unterminated_inline_code": "{{" * 20000,
    "many_inline_code_spans": "{{a}} " * 12000,
    "unterminated_panels": "{panel:" * 9000,
    "panel_openers_before_one_brace": "{panel:" * 128000 + "}",
    "many_table_headers": "||a||\n" * 100000,
    "unterminated_colors": "{color:" * 12000,
    "unterminated_code_blocks": "{code:a}" * 8000,
    "repeated_alt_params": "!a|" + "alt=x" * 6000,
    "image_sources_without_terminator": "!a" * 30000,
    "open_angle_brackets": "<" * 60000,
}


@pytest.mark.parametrize(
    "text",
    list(CLEAN_JIRA_TEXT_INPUTS.values()),
    ids=list(CLEAN_JIRA_TEXT_INPUTS),
)
def test_clean_jira_text_finishes_in_budget(
    jira: JiraPreprocessor, text: str, run_conversion: Callable[..., Any]
) -> None:
    _finishes_in_budget(run_conversion, jira.clean_jira_text, text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "[PROJ-1|https://jira.example.invalid/browse/PROJ-1|smart-link]",
            "[PROJ-1](https://jira.example.invalid/browse/PROJ-1)",
        ),
        (
            "see [x|https://site.example/wiki/spaces/S/pages/1/My+Page?a=1"
            "|smart-link] and [y|https://other.example/p?q=1|smart-link]",
            "see [My Page](https://site.example/wiki/spaces/S/pages/1/My+Page?a=1)"
            " and [y](https://other.example/p)",
        ),
        (
            "hi [~accountid:abc123] and [~accountid:abc123]",
            "hi User:abc123 and User:abc123",
        ),
        (
            "[docs|https://example.invalid/d] now",
            "[docs](https://example.invalid/d) now",
        ),
        ("plain [note] here", "plain note here"),
        ("use {{a{b}} here", "use `a{b` here"),
        ("{{x}} and {{y}}", "`x` and `y`"),
        ("{panel:title=T}body{panel}", "**T**\nbody"),
        ("{color:red}warm{color}", "warm"),
        ("!pic.png|alt=Pic,width=10!", "![Pic](pic.png)"),
        ("!pic.png|width=10!", "![](pic.png)"),
        ("!pic.png!", "![](pic.png)"),
        ("{code:java}int a;{code}", "```java\nint a;\n```"),
        ("{{a{{b}}", "`a{{b`"),
        ("{{x}y}} {{z}}", "{{x}y}} `z`"),
        ("!a|alt=,x alt=y,z!", "![y](a)"),
        ("[a [b|c] d", "[a [b](c) d"),
        ("[a[b]c", "a[bc"),
        ("[~accountid:a[b] x", "User:a[b x"),
        (
            "[t|https://s.example/wiki/spaces/A/B/pages/1/T?x|smart-link]",
            "[T](https://s.example/wiki/spaces/A/B/pages/1/T?x)",
        ),
    ],
)
def test_clean_jira_text_keeps_conversions(
    jira: JiraPreprocessor, text: str, expected: str
) -> None:
    assert jira.clean_jira_text(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("{panel:title=T{x}body{panel}", "\n**T{x**\nbody\n"),
        ("{color:r{d}x{color}", '<span style=\\"color:r{d\\">x</span>'),
        ("!a!b|w=1!", "![]([](a)b)"),
        ("{{a{{b}}", "`a{{b`"),
    ],
)
def test_jira_to_markdown_keeps_conversions(
    jira: JiraPreprocessor, text: str, expected: str
) -> None:
    assert jira.jira_to_markdown(text) == expected


# --- Markdown -> Jira wiki markup (markdown_to_jira) ----------------------

MARKDOWN_TO_JIRA_INPUTS = {
    "asterisk_run": "*" * 4000,
    "underscore_run": "_" * 4000,
    "mixed_delimiter_run": "*_" * 2000,
    "asterisk_run_between_words": "a" + "*" * 4000 + "b",
    "mixed_runs_between_words": ("a" + "*_" * 2000) * 2 + "b",
    "unpaired_opening_asterisks": "*a " * 20000,
    "unpaired_closing_asterisks": "a* " * 20000 + "*a",
    "literal_asterisk_before_bold": "*a **b** " * 8000,
    "unpaired_bold_openings": "**a " * 20000 + "b**",
    "mixed_run_before_bold": "*_" * 8000 + "a" * 20000 + " **b*_",
    "open_brackets": "[" * 20000,
    "unterminated_link_targets": "[a](" * 15000,
    "open_angle_brackets": "<" * 30000,
    "unterminated_autolinks": "<a:" * 10000,
    "unterminated_color_spans": '<span style="color:#f">' * 4000,
    "unterminated_cite_tags": "<cite>" * 10000,
    "unterminated_image_alts": "![a" * 10000,
    "delimiter_runs_of_falling_length": " ".join("*" * n for n in range(300, 0, -1)),
    "unique_mixed_delimiter_runs": " ".join(
        format(n, "b").replace("0", "*").replace("1", "_") for n in range(2048, 6000)
    ),
    "unterminated_image_sources": "![](x" * 12000,
    "many_inline_code_spans": "`a` " * 20000,
    "many_curly_braces": "{}" * 20000,
    "backslash_run_before_brace_check": "\\" * 30000 + "a{",
    "many_inline_code_braces": "`{a}` " * 10000,
    "blank_lines": "\n" * 16000,
    "blank_lines_before_number": "\n" * 16000 + "1",
}


@pytest.mark.parametrize(
    "text",
    list(MARKDOWN_TO_JIRA_INPUTS.values()),
    ids=list(MARKDOWN_TO_JIRA_INPUTS),
)
def test_markdown_to_jira_finishes_in_budget(
    jira: JiraPreprocessor, text: str, run_conversion: Callable[..., Any]
) -> None:
    _finishes_in_budget(run_conversion, jira.markdown_to_jira, text)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("**bold** and *it* and ***both***", "*bold* and _it_ and *both*"),
        ("__strong__ and _em_", "*strong* and _em_"),
        ("snake_case_name", r"snake\_case\_name"),
        ("[a](https://x.example/p?f[a]=1)", "[a|https://x.example/p?f[a]=1]"),
        ("[a [b](https://x.example)", "[a [b|https://x.example]"),
        ("<https://x.example/a>", "[https://x.example/a]"),
        ("<user@example.invalid>", "[user@example.invalid]"),
        ("<cite>c</cite> <del>d</del> <sup>s</sup>", "??c?? -d- ^s^"),
        ('<span style="color:#ff0000">red</span>', "{color:#ff0000}red{color}"),
        (
            '<span style="color:#f00">a</span> <span style="color:#0f0">b</span>',
            "{color:#f00}a{color} {color:#0f0}b{color}",
        ),
        ("![](https://x.example/i.png)", "!https://x.example/i.png!"),
        ("![Alt](https://x.example/i.png)", "!https://x.example/i.png|alt=Alt!"),
        ("~~gone~~", "-gone-"),
        ("use `a_b` and `c`", "use {{a_b}} and {{c}}"),
        ("```python\nx = 1\n```", "{code:python}\nx = 1\n{code}"),
        ("****bold****", "*bold*"),
        ("*" * 9, "*" * 9),
        ("**_x_** and *****y*****", "*_x_* and *y*"),
        ("[a](b[c)", "[a|b[c]"),
        ("<a:b<c>", "[a:b<c]"),
        ("<cite>a<cite>b</cite>", "??a[cite]b??"),
        ("![a[b](c)", "!c|alt=a[b!"),
        ("[a]b](c)", "[a]b](c)"),
    ],
)
def test_markdown_to_jira_keeps_conversions(
    jira: JiraPreprocessor, text: str, expected: str
) -> None:
    assert jira.markdown_to_jira(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("\n\n  - a\nb", "*** a\nb"),
        (" \n 1. x\n\n2. y", "## x\n# y"),
        ("- a\n  - b\n+ c", "* a\n** b\n* c"),
        ("|h|g|\n|-|-|\n| a | b |\nx\n|c|\n|:-:|", "||h||g||\n|a|b|\nx\n||c||"),
    ],
)
def test_markdown_to_jira_keeps_lists_and_tables(
    jira: JiraPreprocessor, text: str, expected: str
) -> None:
    assert jira.markdown_to_jira(text) == expected


def test_jira_to_markdown_keeps_table_separators(jira: JiraPreprocessor) -> None:
    assert jira.jira_to_markdown("||a||b||\n|1|2|\n||x||") == (
        "|a|b|\n|---|---|\n|1|2|\n|x|\n|---|"
    )


def test_emphasis_on_long_delimiter_run_stays_small(jira: JiraPreprocessor) -> None:
    """The extra allocation peak for a 128,000-character run stays under 32 MiB."""
    text = "x" + "*_" * 64000 + "x"
    tracemalloc.start()
    try:
        jira.markdown_to_jira(text)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 32 * 2**20


def test_bracketed_text_after_wiki_link_keeps_link_unlike_base(
    jira: JiraPreprocessor,
) -> None:
    """Intended difference from base 9336987, which gave ``a](b) [c x``.

    Base dropped the brackets of ``[c]`` by running on from the ``](`` of the
    link before it, which broke that link.
    """
    assert jira.jira_to_markdown("[a|b] [c] x") == "[a](b) c x"


def test_mention_inside_mention_is_replaced_once_unlike_base(
    jira: JiraPreprocessor,
) -> None:
    """Intended difference from base 9336987.

    Base replaced each mention string everywhere, one after another, so the
    inner ``[~accountid:abc]`` was also rewritten inside the outer mention:
    ``User:abc and[~accountid: User:abc``. Each match is now replaced once.
    """
    text = "[~accountid:abc] and[~accountid: [~accountid:abc]"
    assert jira.clean_jira_text(text) == "User:abc andUser: [~accountid:abc"


def test_restore_blocks_restores_nested_placeholders() -> None:
    """A stored block may hold a placeholder stored before it."""
    storage = ["inner", "outer(\x00P0\x00)"]
    assert _restore_blocks("[\x00P1\x00|\x00P0\x00]", storage, "P") == (
        "[outer(inner)|inner]"
    )


def test_restore_blocks_leaves_unknown_placeholders() -> None:
    storage = ["a"]
    text = "\x00P0\x00 \x00P7\x00 \x00P00\x00 \x00P" + "9" * 5000 + "\x00"
    assert _restore_blocks(text, storage, "P") == (
        "a \x00P7\x00 \x00P00\x00 \x00P" + "9" * 5000 + "\x00"
    )


# --- Confluence storage -> Markdown (process_html_content) ----------------


def test_inline_code_macro_after_backtick_run_finishes_in_budget(
    run_conversion: Callable[..., Any],
) -> None:
    line = "| " + "`" * 20000 + "y | ``` "
    text = line + "\x00MCPCODEMACRO0\x00 ``` |"
    _finishes_in_budget(
        run_conversion,
        _restore_code_macro_blocks,
        text,
        {"\x00MCPCODEMACRO0\x00": "```\nx\n```"},
    )


def test_inline_code_macro_opening_is_last_backtick_run() -> None:
    line = "| ``x`` y | ``` "
    text = line + "\x00MCPCODEMACRO0\x00 ``` |"
    assert _restore_code_macro_blocks(
        text, {"\x00MCPCODEMACRO0\x00": "```\nz\n```"}
    ) == ("| ``x`` y | ``` z ``` |")


def test_table_cell_backtick_run_next_to_code_macro_finishes_in_budget(
    base: BasePreprocessor, run_conversion: Callable[..., Any]
) -> None:
    html = (
        "<table><tr><td>" + "`" * 20000 + "y</td><td>" + _CODE_MACRO + "</td></tr>"
        "</table>"
    )
    _finishes_in_budget(run_conversion, base.process_html_content, html)


def test_many_code_macro_placeholders_restore_in_budget(
    run_conversion: Callable[..., Any],
) -> None:
    count = 12000
    code_blocks = {f"\x00MCPCODEMACRO{i}\x00": f"```\nx{i}\n```" for i in range(count)}
    markdown = "\n\n".join(f"```\n{placeholder}\n```" for placeholder in code_blocks)
    restored = _finishes_in_budget(
        run_conversion, _restore_code_macro_blocks, markdown, code_blocks
    )
    assert restored == "\n\n".join(code_blocks.values())


def test_many_inline_code_macro_placeholders_restore_in_budget(
    run_conversion: Callable[..., Any],
) -> None:
    count = 12000
    code_blocks = {f"\x00MCPCODEMACRO{i}\x00": f"```\nx{i}\n```" for i in range(count)}
    markdown = "|" + "|".join(f" `{placeholder}` " for placeholder in code_blocks)
    restored = _finishes_in_budget(
        run_conversion, _restore_code_macro_blocks, markdown + "|", code_blocks
    )
    assert restored == "|" + "|".join(f" ``` x{i} ``` " for i in range(count)) + "|"


def test_many_sibling_code_macros_convert_in_budget(
    base: BasePreprocessor, run_conversion: Callable[..., Any]
) -> None:
    code_blocks, html = run_conversion(
        _timed_soup, base._process_code_macros_in_soup, _CODE_MACRO * 8000, timeout=60
    )
    assert list(code_blocks.values()) == ["```\nx\n```"] * 8000
    assert (
        html
        == "<pre><code>\x00MCPCODEMACRO"
        + (
            "\x00</code></pre><pre><code>\x00MCPCODEMACRO".join(
                str(i) for i in range(8000)
            )
        )
        + "\x00</code></pre>"
    )


def test_sibling_code_macros_keep_markdown(base: BasePreprocessor) -> None:
    html = "".join(
        f"<p>p{i}</p>" + _CODE_MACRO.replace("[x]", f"[x{i}]") for i in range(3)
    )
    _, markdown = base.process_html_content(html)
    assert markdown == "\n\n".join(f"p{i}\n\n```\nx{i}\n```" for i in range(3))


@pytest.mark.parametrize(
    ("tag", "depth", "process"),
    [
        ("ac:link", 3000, "_process_user_mentions_in_soup"),
        ("ac:image", 1500, "_process_images_in_soup"),
        ('ac:structured-macro ac:name="code"', 3000, "_process_code_macros_in_soup"),
    ],
    ids=["nested_links", "nested_images", "nested_code_macros"],
)
def test_nested_storage_elements_finish_in_budget(
    base: BasePreprocessor,
    tag: str,
    depth: int,
    process: str,
    run_conversion: Callable[..., Any],
) -> None:
    run_conversion(_timed_soup, getattr(base, process), f"<{tag}>" * depth, timeout=60)


@pytest.mark.parametrize(
    ("element", "process"),
    [
        (
            '<ac:image><ri:url ri:value="https://i.example/a.png"/></ac:image>',
            "_process_images_in_soup",
        ),
        (
            '<ac:link><ri:user ri:account-id="u"/></ac:link>',
            "_process_user_mentions_in_soup",
        ),
        (
            '<ac:structured-macro ac:name="expand"><ac:rich-text-body>'
            "<p>a</p><p>b</p></ac:rich-text-body></ac:structured-macro>",
            "_process_remaining_macros_in_soup",
        ),
    ],
    ids=["sibling_images", "sibling_links", "sibling_macros"],
)
def test_sibling_storage_elements_finish_in_budget(
    base: BasePreprocessor,
    element: str,
    process: str,
    run_conversion: Callable[..., Any],
) -> None:
    _, html = run_conversion(
        _timed_soup, getattr(base, process), element * 8000, timeout=60
    )
    assert "ac:" not in html


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        (
            '<ac:image><ri:url ri:value="https://i.example/a.png"/>'
            '<ac:image><ri:attachment ri:filename="f.png"/></ac:image></ac:image>',
            "![f.png](f.png)",
        ),
        (
            '<ac:structured-macro ac:name="code"><ac:structured-macro ac:name="info">'
            "<ac:plain-text-body><![CDATA[x]]></ac:plain-text-body>"
            "</ac:structured-macro></ac:structured-macro>",
            "```\nx\n```",
        ),
        (
            '<ac:link><ac:link><ri:user ri:account-id="u"/></ac:link></ac:link>',
            "@user\\_u",
        ),
    ],
    ids=["nested_image", "nested_code_macro", "nested_link"],
)
def test_nested_storage_elements_keep_markdown(
    base: BasePreprocessor, html: str, expected: str
) -> None:
    """The outer element takes the first matching child anywhere below it."""
    _, markdown = base.process_html_content(html)
    assert markdown == expected


def test_sibling_storage_elements_keep_markdown(base: BasePreprocessor) -> None:
    html = (
        '<ac:image><ri:url ri:value="https://i.example/a.png"/></ac:image>'
        '<ac:link><ri:user ri:account-id="u"/></ac:link>'
        '<ac:structured-macro ac:name="expand"><ac:rich-text-body>'
        "<p>a</p><p>b</p></ac:rich-text-body></ac:structured-macro>"
    ) * 3
    _, markdown = base.process_html_content(html)
    assert (
        markdown
        == "![a.png](https://i.example/a.png)@user\\_u\n\na\n\nb\n\n" * 2
        + ("![a.png](https://i.example/a.png)@user\\_u\n\na\n\nb")
    )


@pytest.mark.parametrize(
    "html",
    [
        "<ol>" + "<li>a</li>" * 6000 + "</ol>",
        "<table><thead>" + "<tr><td>a</td></tr>" * 3000 + "</thead></table>",
    ],
    ids=["long_ordered_list", "many_header_rows"],
)
def test_long_lists_and_tables_finish_in_budget(
    base: BasePreprocessor, html: str, run_conversion: Callable[..., Any]
) -> None:
    _finishes_in_budget(run_conversion, base.process_html_content, html)


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<ol><li>a</li><li>b</li><li>c</li></ol>", "1. a\n2. b\n3. c"),
        ('<ol start="4"><li>a</li><li>b</li></ol>', "4. a\n5. b"),
        (
            "<ol><li>a<ol><li>x</li><li>y</li></ol></li><li>b</li></ol>",
            "1. a\n   1. x\n   2. y\n2. b",
        ),
        ("<ol><li>a\n<p>more</p></li><li>b</li></ol>", "1. a\n\n   more\n2. b"),
        ("<ul><li>a<ul><li>b</li></ul></li></ul>", "* a\n  + b"),
        (
            "<table><thead><tr><th>h</th></tr></thead>"
            "<tbody><tr><td>v</td></tr></tbody></table>",
            "| h |\n| --- |\n| v |",
        ),
        (
            "<table><thead><tr><td>a</td></tr><tr><td>b</td></tr></thead></table>",
            "|  |\n| --- |\n| a |\n| b |",
        ),
        (
            "<table><tr><td>a</td></tr><tr><td>b</td></tr></table>",
            "|  |\n| --- |\n| a |\n| b |",
        ),
    ],
)
def test_lists_and_tables_keep_markdown(
    base: BasePreprocessor, html: str, expected: str
) -> None:
    _, markdown = base.process_html_content(html)
    assert markdown.strip() == expected


def test_storage_references_keep_conversions(base: BasePreprocessor) -> None:
    html = (
        '<p><ac:link><ri:user ri:account-id="acc-1"/></ac:link> '
        '<ac:image ac:width="20"><ri:attachment ri:filename="pic.png"/>'
        "</ac:image> "
        '<ac:image><ri:url ri:value="https://img.example/a/b.png"/></ac:image></p>'
        + _CODE_MACRO.replace(
            "<ac:plain", '<ac:parameter ac:name="language">py</ac:parameter><ac:plain'
        )
    )
    _, markdown = base.process_html_content(html, content_id="42")
    assert "@user\\_acc-1" in markdown
    assert (
        "![pic.png](https://example.invalid/wiki/download/attachments/42/pic.png)"
        in markdown
    )
    assert "![b.png](https://img.example/a/b.png)" in markdown
    assert "```py\nx\n```" in markdown


@pytest.mark.parametrize(
    "text",
    ["<a>", "<<a>", "<a<>", "<>", "<>|>", "a > b < c", "x <b", "> <", "<\n>", ""],
)
def test_contains_html_tag_matches_regex_search(text: str) -> None:
    assert _contains_html_tag(text) == bool(re.search(r"<[^>]+>", text))


def _convert_dot_run(prefix: str) -> None:
    from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor

    confluence = ConfluencePreprocessor(base_url="https://example.atlassian.net")
    confluence.markdown_to_confluence_storage(prefix + "." * 64000)


@pytest.mark.parametrize("prefix", ["http://a", "https://a", "ftp://a", "www.a"])
def test_short_url_with_dot_run_converts_in_budget(
    prefix: str, run_conversion: Callable[..., None]
) -> None:
    # A short URL followed by a run of dots made magiclink backtrack in
    # exponential (before pymdown-extensions 11.0.1) or quadratic (12.x) time
    # inside one regex call, which no signal interrupts and the converter's
    # fallback would run again, so the call runs in a child process.
    run_conversion(_convert_dot_run, prefix, timeout=30)


def test_magic_link_pattern_matches_like_stock() -> None:
    import random

    from pymdownx import magiclink

    from mcp_atlassian.preprocessing.confluence import _MAGIC_LINK_RE

    if _MAGIC_LINK_RE is None:
        pytest.skip("installed magiclink has no host part to cut")
    stock = re.compile(magiclink.RE_LINK, re.DOTALL | re.UNICODE)
    rng = random.Random(0)
    alphabet = "a_-.=(/)?#w:ht\u00fc1 "
    for _ in range(20000):
        body = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 14)))
        text = rng.choice(["http://", "https://", "ftp://", "www.", ""]) + body
        for pos in range(len(text)):
            a = stock.match(text, pos)
            b = _MAGIC_LINK_RE.match(text, pos)
            assert (a and (a.span(), a.group("www"))) == (
                b and (b.span(), b.group("www"))
            ), text


# --- Growth at four times the size, in a child process ------------------

#: Inputs whose time grew with the square of their size (or that raised
#: RecursionError) on 62e2953. Each entry is (entry point, input built from
#: ``k``, ``k``); ``k`` and ``4 * k`` make complete documents of about 32
#: and 128 KiB, or nesting depths, that took seconds or minutes before.
#: Links, inline HTML, code spans, emphases and paragraphs grew only a
#: little faster than linear before, so they use a larger ``k`` where that
#: growth is clear; their larger inputs pass the converter's work limits
#: and fall back quickly now.
_GROWTH_CASES = {
    "md_open_brackets": ("conf_write", "'[' * k", 16384),
    # Unlike md_open_brackets (never closes, so _PairScanner's unmatched-tail
    # path runs), this closes every bracket, which used to re-scan the whole
    # span from each opener instead of reusing the one pass's cached pairs.
    "md_balanced_nested_brackets": (
        "conf_write",
        "'[' * k + 'a' * 20 + ']' * k",
        10000,
    ),
    # Disjoint groups leave fresh pairs beyond the trusted suffix boundary.
    "md_disjoint_nested_brackets": (
        "conf_write",
        "'![' * k + 'a' * 20 + ']' * k + ' ' + '[' * k + ']' * k",
        6000,
    ),
    "md_open_bracket_before_link": ("conf_write", "'[ [a](b) ' * k", 3500),
    "md_links": ("conf_write", "'[a](b) ' * k", 36000),
    "md_open_link_targets": ("conf_write", "'[a](' * k", 4096),
    "md_tilde_after_punctuation": ("conf_write", "'.~a ' * k", 4096),
    "md_open_footnote_refs": ("conf_write", "'[^a ' * k", 4096),
    "md_heading_lines": ("conf_write", "'# a\\n' * k", 8192),
    "md_rule_lines": ("conf_write", "'---\\n' * k", 8192),
    "md_fenced_blocks": ("conf_write", "'```\\nx\\n```\\n' * k", 2730),
    "md_open_tags": ("conf_write", "'<a b' * k", 8192),
    "md_inline_html": ("conf_write", "'<b>' * k", 43688),
    "md_code_spans": ("conf_write", "'`c` ' * k", 32768),
    "md_emphases": ("conf_write", "'*e* ' * k", 32768),
    "md_quoted_headings": ("conf_write", "'> a\\n# b\\n' * k", 4096),
    "md_headings_after_pipes": ("conf_write", "'|a\\n# h\\n' * k", 4681),
    "md_admonitions": ("conf_write", "'!!! note\\n# h\\n' * k", 2340),
    "md_deep_indentation": (
        "conf_write",
        # The text grows with the square of the depth, so 4 * k is 4x the text.
        "''.join('  ' * i + '- a\\n' for i in range(int(k**0.5)))",
        256 * 256,
    ),
    "md_paragraphs": ("conf_write", "'a\\n\\n' * k", 21800),
    "jira_fence_runs": ("jira_read", "'```' * k", 10500),
    "jira_unclosed_fences": ("jira_read", "'x```\\n' * k", 6500),
    # A bare URL closed by a long run of unbalanced brackets: recounting the
    # whole URL for every bracket trimmed was quadratic.
    "jira_write_bare_url_closing_brackets": (
        "jira_write",
        "'http://a' + ')' * k",
        20000,
    ),
    "adf_open_brackets": ("adf_write", "'[' * k", 32768),
    "adf_open_display_mentions": ("adf_write", "'@[' * k", 16384),
    "adf_open_link_targets": ("adf_write", "'[a](' * k", 8192),
    "adf_open_statuses": ("adf_write", "'{status:title=' * k", 2300),
    "adf_open_wiki_mentions": ("adf_write", "'[~accountid:' * k", 2700),
    "adf_nested_expands": (
        "adf_write",
        "'{expand:x}\\n' * k + 'a\\n' + '{expand}\\n' * k",
        1500,
    ),
    "adf_nested_panels": (
        "adf_write",
        "':::info\\n' * k + 'a\\n' + ':::\\n' * k",
        1500,
    ),
    "adf_read_nested_lists": (
        "adf_read",
        "{'type': 'doc', 'content': [functools.reduce(lambda node, _: "
        "{'type': 'bulletList', 'content': [{'type': 'listItem', 'content': "
        "[{'type': 'paragraph', 'content': [{'type': 'text', 'text': 'b' * 32}]}, "
        "node]}]}, range(k), {'type': 'text', 'text': 'a'})]}",
        1000,
    ),
}


def _measure_growth(entry: str, expression: str, k: int) -> tuple[float, float]:
    import functools
    import logging

    from mcp_atlassian.models.jira.adf import adf_to_text, markdown_to_adf
    from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor

    logging.disable(logging.CRITICAL)
    confluence = ConfluencePreprocessor(base_url="https://example.invalid/wiki")
    jira = JiraPreprocessor(base_url="https://jira.example.invalid")
    call = {
        "conf_write": confluence.markdown_to_confluence_storage,
        "jira_read": jira.clean_jira_text,
        "jira_write": jira.markdown_to_jira,
        "adf_write": lambda text: markdown_to_adf(text, "https://jira.example.invalid"),
        "adf_read": adf_to_text,
    }[entry]
    make = eval("lambda k: " + expression, {"functools": functools})

    def timed(value: Any) -> float:
        start = time.perf_counter()
        call(value)
        return time.perf_counter() - start

    # Alternate sizes so a burst of load reaches both.
    small_value, large_value = make(k), make(4 * k)
    small, large = [], []
    started = time.perf_counter()
    for _ in range(5):
        small.append(timed(small_value))
        # One slow start is a busy runner, so let the next round try again.
        if small[-1] * 4 < GROWTH_MAX_SECONDS:
            large.append(timed(large_value))
        # A slow runner has enough signal after fewer rounds.
        if time.perf_counter() - started > GROWTH_MAX_SECONDS:
            break
    return min(small), min(large, default=float("inf"))


#: Each input is converted at ``k`` and ``4 * k``, five times each in
#: alternation, keeping the best run at each size. Linear work takes about
#: four times as long at four times the size and quadratic work sixteen
#: times, so ``large / small`` above this fails: halfway between them on a
#: log scale, with a factor of two on either side. A limit of 2.5 at twice
#: the size left too little room on runners where the small run is short.
GROWTH_RATIO_LIMIT = 8.0
#: A large run shorter than this passes; such times are mostly noise.
GROWTH_NOISE_SECONDS = 0.2
#: A large run longer than this fails, however it grew. The slowest linear
#: case (headings after pipes) takes about 2 s for its larger input on a Linux
#: CI runner. The hosted macOS Intel runner usually needs up to 7 s, but a
#: slow one took 3.2 s for a smaller input, so 13 s for the larger one is still
#: linear. The ratio above is what catches a return to quadratic work.
GROWTH_MAX_SECONDS = 30.0


def assert_grows_linearly(
    entry: str,
    expression: str,
    k: int,
    run_conversion: Callable[..., tuple[float, float]],
) -> None:
    """Fail when converting ``expression`` at ``4 * k`` grows past linear.

    Runs in a child process: no signal interrupts a long regex call, the
    Confluence converter's fallback would run a slow conversion again, and
    a coverage tracer would slow the pure-Python scans unevenly.
    """
    try:
        small, large = run_conversion(
            _measure_growth, entry, expression, k, timeout=120
        )
    except multiprocessing.TimeoutError:
        pytest.fail(f"conversion at k={k} ran longer than 120 s")
    assert large < GROWTH_MAX_SECONDS, (small, large)
    assert large < GROWTH_NOISE_SECONDS or large < GROWTH_RATIO_LIMIT * small, (
        small,
        large,
    )


@pytest.mark.parametrize(
    ("entry", "expression", "k"),
    list(_GROWTH_CASES.values()),
    ids=list(_GROWTH_CASES),
)
def test_conversion_time_grows_linearly(
    entry: str,
    expression: str,
    k: int,
    run_conversion: Callable[..., tuple[float, float]],
) -> None:
    assert_grows_linearly(entry, expression, k, run_conversion)


# --- Link text scan (Confluence Markdown) ---------------------------------


def _stock_markdown_to_html(content: str) -> str:
    """``markdown_to_html`` with Python-Markdown's own ``getText``."""
    import importlib.util

    from mcp_atlassian.preprocessing import confluence

    spec = importlib.util.find_spec("md2conf.markdown")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    if confluence._MAGIC_LINK_RE is not None:
        module._CONVERTER.inlinePatterns[
            "magic-link"
        ].compiled_re = confluence._MAGIC_LINK_RE
    return str(module.markdown_to_html(content))


_LINK_TOKENS = [
    *"[]()!a ^:*`<>\\\n~='\".",
    "[^1]",
    "[^1]: n",
    "[x]: http://u",
    "![",
    "](",
    "[ref]",
    '\n\n[ref]: /u "t"\n',
    "[a](b)",
    "](c)",
    "\n\n",
    "http://e.x",
    "[[",
    "]]",
    "<a>",
    "\n# h\n",
    "\n---\n",
    "\n```\nx\n```\n",
    "\n~~~\ny\n",
    "\n    - i",
]


def test_storage_conversion_matches_stock(monkeypatch: pytest.MonkeyPatch) -> None:
    import random

    from md2conf.converter import ConfluenceStorageFormatConverter

    from mcp_atlassian.preprocessing import confluence

    preprocessor = confluence.ConfluencePreprocessor(
        base_url="https://example.invalid/wiki"
    )
    rng = random.Random(0)
    texts = [
        "".join(rng.choice(_LINK_TOKENS) for _ in range(rng.randint(0, 30)))
        for _ in range(400)
    ]
    texts += [
        "# T\n\n- [ ] a\n- [x] b\n\n| a | b |\n|---|---|\n| 1 | 2 |\n\n"
        "```py\nx\n```\n\n> q [^1]\n\n[^1]: note\n\n<b>raw</b> ![i](a.png)",
        "[a](b) " * 300 + "\n\n" + "`c` *e* " * 300,
        # Normal documents near and past the old document-wide budgets.
        '[a](b "t") ' * 2000,
        "file~backup " * 2000 + "\n\n~ok~ ^yes^ ==mark==",
        "approx ~5 and ^2 " * 400 + "\n\n~ok~",
        "# a\n" * 1500 + "text\n---",
        "    x\n" + " " * 260 + "y",
        "<b>x</b> " * 2000 + "\n\n<i>y</i>",
        "x<y and a<b " * 500 + "\n\n> q\n\n<b>z</b>",
        # A long paragraph with few matches, and a list item continued by
        # a line of many spaces.
        "a " * 16384 + "*x*",
        "- x\n" + " " * 260 + "y",
        # Adjacent delimiter spans, paired again after the first one.
        "x^2^^3^ a~b~~c~ ==a====b== *a**b*",
        # Disjoint nested groups reuse pairs without extending validity.
        "![" * 40 + "a" * 20 + "]" * 40 + " " + "[" * 40 + "]" * 40,
    ]
    # Random documents longer than the work floors. Some hold URLs that
    # md2conf rejects, so only the HTML is compared.
    for _ in range(5):
        text = "".join(rng.choice(_LINK_TOKENS) for _ in range(3000))
        assert confluence.markdown_to_html(text) == _stock_markdown_to_html(text)
    for text in texts:
        assert confluence.markdown_to_html(text) == _stock_markdown_to_html(text), text
        new = preprocessor.markdown_to_confluence_storage(text)
        with monkeypatch.context() as patched:
            patched.setattr(confluence, "markdown_to_html", _stock_markdown_to_html)
            patched.setattr(
                confluence, "_STORAGE_CONVERTER", ConfluenceStorageFormatConverter
            )
            stock = preprocessor.markdown_to_confluence_storage(text)
        assert _without_task_uuids(new) == _without_task_uuids(stock), text


class TestPairScannerCacheAcrossEdits:
    """``_PairScanner`` caches bracket pairs by distance from the end of the
    text so they survive a prefix edit (an earlier inline match getting
    replaced with a placeholder) as long as the tail is unchanged -- see its
    docstring. Extending how far that cache is trusted (``valid``) must not
    outrun what a given scan actually re-verified against the *current*
    text, or a stale pair computed against an *older* text can get served
    as if it were fresh.
    """

    def test_extending_validity_does_not_bridge_a_stale_gap(self) -> None:
        """Regression: caching three balanced bracket groups, editing a
        character inside the middle one, then re-querying the last group
        first (so its *unaffected* tail gets trusted), then the first group
        (an unrelated scan that used to over-extend `valid` all the way to
        the end), must not let the untouched, now-stale middle group's
        cached close win out over a fresh re-scan."""
        from mcp_atlassian.preprocessing.confluence import _PairScanner

        text = ("[" * 20 + "]" * 20 + "x") * 3
        scanner = _PairScanner("[", "]")
        scanner.close(text, 0)
        scanner.close(text, 41)
        scanner.close(text, 82)

        # Flip one character inside the middle group's run of openers.
        edited = text[:42] + "]" + text[43:]

        scanner.close(edited, 82)
        scanner.close(edited, 0)
        close_41, _ = scanner.close(edited, 41)

        fresh = _PairScanner("[", "]")
        expected, _ = fresh.close(edited, 41)
        assert close_41 == expected == 42

    @pytest.mark.parametrize("disjoint", [False, True])
    def test_still_resolves_a_long_run_of_closing_brackets_in_one_pass(
        self,
        disjoint: bool,
    ) -> None:
        """The fix for the stale-gap case above must not reintroduce the
        O(n^2) behavior the cache exists to avoid: a single nested run that
        closes before the end of the text (unlike an unclosed run, which
        took a different, already-fast path) must still resolve in one
        pass, verified here by counting ``_scan`` calls directly rather
        than by timing."""
        from mcp_atlassian.preprocessing import confluence as confluence_mod

        scan_calls = 0
        original_scan = confluence_mod._PairScanner._scan

        def counting_scan(self: Any, data: str, opener: int) -> None:
            nonlocal scan_calls
            scan_calls += 1
            original_scan(self, data, opener)

        scanner = confluence_mod._PairScanner("[", "]")
        n = 500
        text = "[" * n + "a" * 20 + "]" * n
        scanner._scan = counting_scan.__get__(scanner)  # type: ignore[method-assign]
        if disjoint:
            text += " " + "[" * n + "]" * n
            # Query the later group first, as the image inline pattern does
            # before the plain link pattern visits the earlier bracket run.
            scanner.close(text, 2 * n + 21)
        for index in range(n):
            scanner.close(text, index)

        assert scan_calls <= 2, (
            f"expected at most two scans to resolve the nested runs, got {scan_calls}"
        )


@pytest.mark.parametrize(
    ("limits", "markdown", "converted"),
    [
        (("_TEXT_WORK_PER_CHAR", "_TEXT_WORK_FLOOR"), "x ~a~ y ^b^", "<sub>a</sub>"),
        (("_TEXT_WORK_PER_CHAR", "_TEXT_WORK_FLOOR"), '[a](b "t")', 'title="t"'),
        (("_INLINE_COPY_PER_CHAR", "_INLINE_COPY_FLOOR"), "a *e* b", "<em>"),
        (("_MAX_NESTING_MARKERS",), "- a", "<li>"),
    ],
)
def test_work_limits_reach_the_installed_converter(
    monkeypatch: pytest.MonkeyPatch,
    limits: tuple[str, ...],
    markdown: str,
    converted: str,
) -> None:
    # The limits sit inside Python-Markdown and pymdown-extensions; at zero
    # the syntax they bound must change, or they no longer apply.
    from mcp_atlassian.preprocessing import confluence

    assert converted in confluence.markdown_to_html(markdown)
    for limit in limits:
        monkeypatch.setattr(confluence, limit, 0)
    assert converted not in confluence.markdown_to_html(markdown)


@pytest.mark.parametrize(
    "markdown",
    ["- " * 4000 + "a <b>", "".join("  " * i + "- a <b>\n" for i in range(300))],
    ids=["markers", "indentation"],
)
def test_deeply_nested_markdown_list_keeps_its_text(markdown: str) -> None:
    from mcp_atlassian.preprocessing.confluence import ConfluencePreprocessor

    confluence = ConfluencePreprocessor(base_url="https://example.invalid/wiki")
    storage = confluence.markdown_to_confluence_storage(markdown + "\n\n# after")
    assert "a &lt;b&gt;" in storage
    assert "<h1>after</h1>" in storage


def test_hooks_need_the_parameter_kinds_they_were_written_for() -> None:
    from mcp_atlassian.preprocessing import confluence

    def positional(self: object, lines: list[str]) -> None: ...

    def keyword_only(self: object, *, lines: list[str]) -> None: ...

    assert confluence._has_parameters(positional, ["self", "lines"])
    assert not confluence._has_parameters(keyword_only, ["self", "lines"])


def _converter_hooks() -> dict[str, bool]:
    """Install the hooks on a fresh md2conf converter; report which took."""
    import importlib.util

    from mcp_atlassian.preprocessing import confluence

    spec = importlib.util.find_spec("md2conf.markdown")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    converter = module._CONVERTER
    work = confluence._TextWork()
    confluence._use_linear_link_scans(converter, work)
    confluence._linear_fence_reassembly(converter)
    confluence._linear_start_tags(converter)
    confluence._bound_inline_pass(converter, work)
    return {
        "link": "getLink" in vars(converter.inlinePatterns["link"]),
        "fences": "reassemble" in vars(converter.preprocessors["fenced_code_block"]),
        "tags": "run" in vars(converter.preprocessors["html_block"]),
        "inline": "_InlineProcessor__handleInline"
        in vars(converter.treeprocessors["inline"]),
    }


@pytest.mark.parametrize(
    ("hook", "target", "attribute", "replacement"),
    [
        (
            "link",
            "markdown.inlinepatterns.LinkInlineProcessor",
            "getLink",
            lambda self, data, index, extra=None: ("", None, index, False),
        ),
        (
            "fences",
            "pymdownx.superfences.SuperFencesBlockPreprocessor",
            "reassemble",
            lambda self, lines, required: lines,
        ),
        ("tags", "markdown.htmlparser.htmlparser", "locatetagend", re.compile(">")),
        (
            "inline",
            "markdown.treeprocessors.InlineProcessor",
            "_InlineProcessor__handleInline",
            lambda self, data: data,
        ),
    ],
)
def test_hooks_stay_off_when_the_library_shape_differs(
    monkeypatch: pytest.MonkeyPatch,
    hook: str,
    target: str,
    attribute: str,
    replacement: Any,
) -> None:
    import importlib

    assert _converter_hooks()[hook]
    module_name, _, name = target.rpartition(".")
    owner = getattr(importlib.import_module(module_name), name)
    monkeypatch.setattr(owner, attribute, replacement)
    assert not _converter_hooks()[hook]


def _without_task_uuids(storage: str) -> str:
    """Drop the random task UUIDs that make two conversions differ."""
    return re.sub(r"<ac:task-uuid>[^<]*</ac:task-uuid>", "", storage)


# --- Fenced blocks and deep HTML (Jira and Confluence reads) --------------


def test_fenced_blocks_are_kept_from_html_conversion(base: BasePreprocessor) -> None:
    text = "<b>x</b>\n```html\n<b>y</b>\n```\n```\nno close <i>z</i>"
    assert base._convert_html_to_markdown(text) == (
        "**x**\n```html\n<b>y</b>\n```\n```\nno close *z*"
    )


@pytest.mark.parametrize("tag", ["b", "div", "span", "ul><li"])
def test_deeply_nested_html_converts_to_text(base: BasePreprocessor, tag: str) -> None:
    _, markdown = base.process_html_content(f"<{tag}>" * 3000 + "deep")
    assert "deep" in markdown


def test_deeply_nested_html_in_jira_text_converts_to_text(
    jira: JiraPreprocessor,
) -> None:
    assert jira.clean_jira_text("<span>" * 3000 + "deep") == "deep"


VOID_TAG_INPUTS = {
    "attributes_without_end": "<br" + " a" * 20000,
    "unterminated_double_quotes": '<br a="' * 20000,
    "attributes_without_values": "<br a=" * 20000,
    "tag_names_only": "<br" * 20000,
    "quoted_greater_than_run": '<br a="' + ">" * 40000,
    "cdata_sections": "<![CDATA[x]]><br>" * 20000,
    "comments": "<!--x--><br>" * 20000,
    "unterminated_cdata": "<![CDATA[" * 20000,
    "unquoted_values_without_end": "<br a=b" * 20000,
    "unquoted_attributes_without_end": "<br" + " a=b" * 20000,
}


@pytest.mark.parametrize(
    "text",
    list(VOID_TAG_INPUTS.values()),
    ids=list(VOID_TAG_INPUTS),
)
def test_void_tag_normalization_finishes_in_budget(
    text: str, run_conversion: Callable[..., Any]
) -> None:
    from mcp_atlassian.preprocessing.confluence import _self_close_void_tags

    _finishes_in_budget(run_conversion, _self_close_void_tags, text)
