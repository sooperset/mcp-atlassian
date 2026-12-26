"""Content boundaries that can disappear during a markup conversion."""

from bs4 import BeautifulSoup

from mcp_atlassian.preprocessing.base import (
    BasePreprocessor,
    _extract_fenced_blocks,
    _RightToLeftText,
    _TreeIndex,
    md,
)
from mcp_atlassian.preprocessing.jira import (
    _convert_emphasis,
    _protect_markdown_autolinks,
    _scan_sub,
    _sub_markdown_images,
    _sub_markdown_links,
)


def test_scanner_stops_after_the_last_match() -> None:
    replacements = {0: "one", 2: "two"}

    def convert(start: int, _: int) -> tuple[int, int, str]:
        return start, start + 1, replacements[start]

    assert _scan_sub("X X.", "X", convert) == "one two."


def test_image_uses_matching_download_path_with_base_url_ending_in_slash() -> None:
    page = BasePreprocessor("https://wiki.example/team_/")
    attachments = [
        {"title": "old.png", "_links": {"download": "/archive"}},
        {"title": "map.png", "_links": {"download": "/files/42?version=2"}},
    ]
    html, markdown = page.process_html_content(
        '<ac:image><ri:attachment ri:filename="map.png"/></ac:image>',
        content_id="19",
        attachments=attachments,
    )
    link = "https://wiki.example/team_/files/42?version=2"
    assert f'src="{link}"' in html
    assert f"![map.png]({link})" in markdown


def test_time_preserves_an_explicit_label() -> None:
    _, text = BasePreprocessor().process_html_content(
        '<time datetime="2025-01-01">New Year</time>'
    )
    assert text.strip() == "New Year"


def test_task_without_status_keeps_its_body() -> None:
    _, text = BasePreprocessor().process_html_content(
        "<ac:task-list><ac:task><ac:task-body>Review</ac:task-body>"
        "</ac:task></ac:task-list>"
    )
    assert text.strip() == "Review"


def test_html_code_child_supplies_fence_language() -> None:
    _, text = BasePreprocessor().process_html_content(
        '<pre><code class="pretty language-sql">SELECT 1</code></pre>'
    )
    assert text.strip() == "```sql\nSELECT 1\n```"


def test_single_thead_row_with_data_cells_is_the_header() -> None:
    text = md("<table><thead><tr><td>Title</td></tr></thead></table>")
    assert text.strip().splitlines() == ["| Title |", "| --- |"]


def test_last_allowed_html_level_keeps_emphasis() -> None:
    html = "<div>" * 99 + "<strong>last</strong>" + "</div>" * 99
    assert md(html).strip() == "**last**"


def test_skip_includes_the_last_descendant_but_not_its_sibling() -> None:
    tree = BeautifulSoup("<div><p>one</p></div><p>two</p>", "html.parser")
    first, second = tree.find_all("p")
    index = _TreeIndex(tree, {})
    index.skip(tree.div)
    assert index.inside(first)
    assert not index.inside(second)


def test_read_across_replaced_pieces() -> None:
    text = _RightToLeftText("aXbYc")
    text.replace(3, 4, "second")
    text.replace(1, 2, "first\n")
    assert text.slice(0, len(text)) == "afirst\nbsecondc"
    assert text.find_newline(1) == 6


def test_fence_ends_before_the_following_character() -> None:
    blocks: list[str] = []
    fence = "```py\nx = 1\n```"
    text = _extract_fenced_blocks(fence + "\nNext", blocks, "BLOCK")
    assert blocks == [fence]
    assert text.endswith("\nNext")


def test_image_delimiters_and_trailing_punctuation() -> None:
    assert _sub_markdown_images("![](p.png). ![alt]xq.png)") == "!p.png!. ![alt]xq.png)"


def test_empty_and_unclosed_link_targets_stay_literal() -> None:
    assert _sub_markdown_links("[a]() [b](url") == "[a]() [b](url"


def test_autolinks_require_a_local_part_and_preserve_email_addresses() -> None:
    text = "<@example.com> <a_b@example.com>"
    assert _protect_markdown_autolinks(text, str.upper) == (
        "<@example.com> <A_B@EXAMPLE.COM>"
    )


def test_long_emphasis_closes_at_the_full_delimiter() -> None:
    assert _convert_emphasis("****a*b****!") == "*a*b*!"
