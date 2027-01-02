"""
Atlassian Document Format (ADF) utilities.

This module provides utilities for converting between ADF and other formats.
Supports both ADF → plain text (for reading) and Markdown → ADF (for writing).
"""

import bisect
import copy
import json
import re
from collections.abc import Callable, Iterator
from datetime import datetime, timezone
from typing import Any

from mcp_atlassian.utils.markdown import link_target_end, table_cells

_MEDIA_NODE_TYPES = frozenset({"media", "mediaSingle", "mediaGroup"})
_JIRA_ISSUE_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9_/-])"
    r"([A-Z][A-Z0-9_]+-\d+(?:-\d+)*)"
    r"(?![A-Za-z0-9_/-])"
)
_VALID_STATUS_COLORS = frozenset(
    {"neutral", "purple", "blue", "red", "yellow", "green"}
)


class _InlineMatch:
    """A match of the inline syntax: its span and its named groups."""

    __slots__ = ("end", "groups", "start")

    def __init__(self, start: int, end: int, **groups: str | None) -> None:
        self.start = start
        self.end = end
        self.groups = groups


_LONE_STAR = re.compile(r"(?<!\*)\*(?!\*)")
_INLINE_START = re.compile(r"[\[@`{*~!]")
_WORD_RUN = re.compile(r"\w+")
# A link body up to its first ")": the href, in whitespace-separated pieces
# that cannot start a title, then an optional quoted title.
_LINK_HREF = r"(?P<href>\S+(?:\s+[^\s\"'(]\S*)*)"
_LINK_TITLED = re.compile(_LINK_HREF + r"(?:\s+(?P<title>\"[^\"]*\"|'[^']*'))?\s*")
# A body whose first ")" falls inside a title, which then runs past it.
_LINK_TITLE_CUT = re.compile(_LINK_HREF + r"\s+(?P<title>\"[^\"]*|'[^']*|\([^)]*)")
_LINK_TAIL = re.compile(r"\s*\)")
_SPACE = re.compile(r"\s")


class _InlineScanner:
    r"""Leftmost matches of the inline syntax, as ``re.finditer`` finds them.

    The syntax was one regex of nine alternatives, tried in this order
    (pattern order matters: mention before link, bold before italic; status
    after code so a backticked ``{status:...}`` stays literal)::

        \[~accountid:(?P<wiki_mention_id>[^\]]+)\]
        @\[(?P<display_mention_text>[^\]]+)\]
            \(accountid:(?P<display_mention_id>[^)]+)\)
        `(?P<code_inner>[^`]+)`
        \{status:(?:color=(?P<status_color>\w+)\|)?title=(?P<status_title>[^}]+)\}
        \*\*(?P<bold_inner>.+?)\*\*
        ~~(?P<strike_inner>.+?)~~
        !\[(?P<image_alt>[^\]]*)\]\((?P<image_src>[^)\s]+)\)
        \[(?P<link_text>[^\]]+)\]\((?P<link_href>[^)]+)\)
        (?<!\*)\*(?!\*)(?P<italic_inner>.+?)(?<!\*)\*(?!\*)

    The link line is the stock form; a link may also carry a CommonMark
    title (``[t](href "title")``), split off into ``link_title``, and a
    quoted or parenthesised title may run past the first ``)``.

    Each body ends at the first closer after it, on the same line for
    ``.+?``, so where the next closer is fixes the match. The regex found it
    by scanning on from every opener: a line of unclosed ``[`` was scanned to
    its end once for each ``[``. This scanner looks the next closer up in a
    sorted list of its positions.
    """

    def __init__(self, text: str) -> None:
        self.text = text
        self._positions: dict[str, list[int]] = {}

    def _next(self, closer: str, pos: int) -> int:
        """Return the first position >= ``pos`` of ``closer``, or -1."""
        positions = self._positions.get(closer)
        if positions is None:
            if closer == "*":
                found = _LONE_STAR.finditer(self.text)
            else:
                # Every position, also inside a run: "***" has "**" at 0 and 1.
                found = re.finditer(f"(?={re.escape(closer)})", self.text)
            positions = self._positions[closer] = [m.start() for m in found]
        index = bisect.bisect_left(positions, pos)
        return positions[index] if index < len(positions) else -1

    def _close(self, closer: str, pos: int) -> int:
        """Return the first ``closer`` after a non-empty body at ``pos``."""
        close = self._next(closer, pos)
        return close if close > pos else -1

    def _close_on_line(self, closer: str, pos: int) -> int:
        """Like ``_close``, for a body that cannot cross a line break."""
        close = self._next(closer, pos + 1)
        if close < 0:
            return -1
        newline = self._next("\n", pos)
        return close if newline < 0 or newline >= close else -1

    def match(self, start: int) -> _InlineMatch | None:
        """Return the match at ``start``, trying the alternatives in order."""
        text = self.text
        char = text[start]
        if char == "[":
            if text.startswith("[~accountid:", start):
                body = start + 12
                if (close := self._close("]", body)) >= 0:
                    return _InlineMatch(
                        start, close + 1, wiki_mention_id=text[body:close]
                    )
            return self._link(start)
        if char == "@":
            return self._display_mention(start)
        if char == "!":
            return self._image(start)
        if char == "`":
            if (close := self._close("`", start + 1)) >= 0:
                return _InlineMatch(
                    start, close + 1, code_inner=text[start + 1 : close]
                )
            return None
        if char == "{":
            return self._status(start)
        if char == "*":
            if text.startswith("**", start):
                body = start + 2
                if (close := self._close_on_line("**", body)) >= 0:
                    return _InlineMatch(start, close + 2, bold_inner=text[body:close])
                return None
            if start == 0 or text[start - 1] != "*":
                body = start + 1
                if (close := self._close_on_line("*", body)) >= 0:
                    return _InlineMatch(start, close + 1, italic_inner=text[body:close])
            return None
        if text.startswith("~~", start):
            body = start + 2
            if (close := self._close_on_line("~~", body)) >= 0:
                return _InlineMatch(start, close + 2, strike_inner=text[body:close])
        return None

    def _link_target(self, href: int) -> tuple[int, str, str | None] | None:
        """Parse a link body at ``href``: its closing paren, href and title."""
        text = self.text
        if (end := self._close(")", href)) < 0:
            return None
        end = link_target_end(text, href, end)
        link_href, link_title = text[href:end], None
        if titled := _LINK_TITLED.fullmatch(link_href):
            link_href, link_title = titled["href"], titled["title"]
        elif cut := _LINK_TITLE_CUT.fullmatch(link_href):
            # The first ")" sits inside a title; the link closes after it.
            opener = cut["title"][0]
            title_end = end if opener == "(" else self._next(opener, end)
            tail = _LINK_TAIL.match(text, title_end + 1) if title_end >= 0 else None
            if tail:
                link_href = cut["href"]
                link_title = text[href + cut.start("title") : title_end + 1]
                end = tail.end() - 1
        return end, link_href, link_title[1:-1] if link_title else None

    def _link(self, start: int) -> _InlineMatch | None:
        text = self.text
        close = self._close("]", start + 1)
        if close < 0 or not text.startswith("(", close + 1):
            return None
        if (target := self._link_target(close + 2)) is None:
            return None
        end, link_href, link_title = target
        return _InlineMatch(
            start,
            end + 1,
            link_text=text[start + 1 : close],
            link_href=link_href,
            link_title=link_title,
        )

    def _image(self, start: int) -> _InlineMatch | None:
        text = self.text
        if not text.startswith("![", start):
            return None
        # The alt text may be empty, so the closer can sit right at the body.
        close = self._next("]", start + 2)
        if close < 0 or not text.startswith("(", close + 1):
            return None
        # The body reads as a link's does: the source, then an optional title.
        if (target := self._link_target(close + 2)) is None:
            return None
        end, image_src, image_title = target
        # The source cannot hold whitespace.
        if _SPACE.search(image_src):
            return None
        return _InlineMatch(
            start,
            end + 1,
            image_alt=text[start + 2 : close],
            image_src=image_src,
            image_title=image_title,
        )

    def _display_mention(self, start: int) -> _InlineMatch | None:
        text = self.text
        if not text.startswith("@[", start):
            return None
        close = self._close("]", start + 2)
        if close < 0 or not text.startswith("(accountid:", close + 1):
            return None
        account = close + 12
        if (end := self._close(")", account)) < 0:
            return None
        return _InlineMatch(
            start,
            end + 1,
            display_mention_text=text[start + 2 : close],
            display_mention_id=text[account:end],
        )

    def _status(self, start: int) -> _InlineMatch | None:
        text = self.text
        if not text.startswith("{status:", start):
            return None
        pos = start + 8
        color = None
        if text.startswith("color=", pos):
            run = _WORD_RUN.match(text, pos + 6)
            if run is None or not text.startswith("|", run.end()):
                return None
            color = run.group()
            pos = run.end() + 1
        if not text.startswith("title=", pos):
            return None
        title = pos + 6
        if (close := self._close("}", title)) < 0:
            return None
        return _InlineMatch(
            start, close + 1, status_color=color, status_title=text[title:close]
        )


def _inline_matches(text: str) -> Iterator[_InlineMatch]:
    """Yield the inline syntax matches of ``text`` from left to right."""
    scanner = _InlineScanner(text)
    pos = 0
    for candidate in _INLINE_START.finditer(text):
        start = candidate.start()
        if start < pos:
            continue
        if (found := scanner.match(start)) is not None:
            yield found
            pos = found.end


def _append_text_nodes(
    nodes: list[dict[str, Any]],
    text: str,
    jira_base_url: str = "",
    marks: list[dict[str, Any]] | None = None,
) -> None:
    """Append text nodes, linking Jira issue keys when a base URL is known."""
    if not text:
        return

    normalized_base_url = jira_base_url.rstrip("/")
    if not normalized_base_url:
        node: dict[str, Any] = {"type": "text", "text": text}
        if marks:
            node["marks"] = marks
        nodes.append(node)
        return

    pos = 0
    for match in _JIRA_ISSUE_KEY_RE.finditer(text):
        if match.start() > pos:
            node = {"type": "text", "text": text[pos : match.start()]}
            if marks:
                node["marks"] = marks
            nodes.append(node)

        issue_key = match.group(1)
        link_marks = [
            *(marks or []),
            {
                "type": "link",
                "attrs": {"href": f"{normalized_base_url}/browse/{issue_key}"},
            },
        ]
        nodes.append({"type": "text", "text": issue_key, "marks": link_marks})
        pos = match.end()

    if pos < len(text):
        node = {"type": "text", "text": text[pos:]}
        if marks:
            node["marks"] = marks
        nodes.append(node)


def _parse_inline_formatting(
    text: str, jira_base_url: str = ""
) -> list[dict[str, Any]]:
    """Parse inline Markdown formatting into ADF inline nodes.

    Handles: bold (**), italic (*), inline code (`), links ([text](url)),
    strikethrough (~~), Jira-flavored user mentions
    ([~accountid:ACCOUNT_ID] or @[Display Name](accountid:ACCOUNT_ID)), and
    status lozenges ({status:color=green|title=Done}).

    Bare Jira issue keys are converted to links when ``jira_base_url`` is set.

    The [~accountid:...] mention syntax mirrors what Jira's v2 wiki text
    returns when a real ADF mention is read back, so the read and write paths
    are symmetric. The display-name syntax also includes the mention text in
    the ADF node.

    The {status:...} syntax follows Jira wiki markup conventions. ``color`` is
    optional and falls back to "neutral" when omitted or unrecognized.

    Args:
        text: Raw text potentially containing inline Markdown formatting.
        jira_base_url: Jira base URL used to link bare issue keys.

    Returns:
        List of ADF inline nodes (text nodes with optional marks, plus
        mention nodes when [~accountid:...] or
        @[Display Name](accountid:...) is present, plus status nodes when
        {status:...} is present).
    """
    if not text:
        return []

    nodes: list[dict[str, Any]] = []
    pos = 0
    for m in _inline_matches(text):
        # Add any plain text before this match
        if m.start > pos:
            plain = text[pos : m.start]
            _append_text_nodes(nodes, plain, jira_base_url)

        if m.groups.get("wiki_mention_id") is not None:
            nodes.append(
                {
                    "type": "mention",
                    "attrs": {"id": m.groups.get("wiki_mention_id")},
                }
            )
        elif m.groups.get("display_mention_id") is not None:
            nodes.append(
                {
                    "type": "mention",
                    "attrs": {
                        "id": m.groups.get("display_mention_id"),
                        "text": f"@{m.groups.get('display_mention_text')}",
                    },
                }
            )
        elif m.groups.get("code_inner") is not None:
            nodes.append(
                {
                    "type": "text",
                    "text": m.groups.get("code_inner"),
                    "marks": [{"type": "code"}],
                }
            )
        elif m.groups.get("status_title") is not None:
            color = (m.groups.get("status_color") or "neutral").lower()
            if color not in _VALID_STATUS_COLORS:
                color = "neutral"
            nodes.append(
                {
                    "type": "status",
                    "attrs": {
                        "text": m.groups.get("status_title"),
                        "color": color,
                        "style": "",
                    },
                }
            )
        elif m.groups.get("bold_inner") is not None:
            _append_text_nodes(
                nodes,
                m.groups.get("bold_inner"),
                jira_base_url,
                [{"type": "strong"}],
            )
        elif m.groups.get("strike_inner") is not None:
            _append_text_nodes(
                nodes,
                m.groups.get("strike_inner"),
                jira_base_url,
                [{"type": "strike"}],
            )
        elif (image_src := m.groups.get("image_src")) is not None:
            # ADF has no inline node for an external image, so keep the
            # image reachable as a link instead of losing it (#1679).
            image_attrs: dict[str, Any] = {"href": image_src}
            if image_title := m.groups.get("image_title"):
                image_attrs["title"] = image_title
            nodes.append(
                {
                    "type": "text",
                    "text": (m.groups.get("image_alt") or "").strip() or image_src,
                    "marks": [{"type": "link", "attrs": image_attrs}],
                }
            )
        elif m.groups.get("link_text") is not None:
            link_attrs: dict[str, Any] = {"href": m.groups.get("link_href")}
            # An optional Markdown title follows the URL and is not part of it.
            if title := m.groups.get("link_title"):
                link_attrs["title"] = title
            nodes.append(
                {
                    "type": "text",
                    "text": m.groups.get("link_text"),
                    "marks": [{"type": "link", "attrs": link_attrs}],
                }
            )
        elif m.groups.get("italic_inner") is not None:
            _append_text_nodes(
                nodes,
                m.groups.get("italic_inner"),
                jira_base_url,
                [{"type": "em"}],
            )

        pos = m.end

    # Remaining plain text after last match
    if pos < len(text):
        remaining = text[pos:]
        _append_text_nodes(nodes, remaining, jira_base_url)

    # If no patterns matched, return the whole thing as plain text
    if not nodes and text:
        _append_text_nodes(nodes, text, jira_base_url)

    return nodes


def _make_paragraph(text: str, jira_base_url: str = "") -> dict[str, Any]:
    """Create an ADF paragraph node from text with inline formatting."""
    content = _parse_inline_formatting(text, jira_base_url)
    if not content:
        content = [{"type": "text", "text": ""}]
    return {"type": "paragraph", "content": content}


def _make_list_item(text: str, jira_base_url: str = "") -> dict[str, Any]:
    """Create an ADF listItem node wrapping a paragraph."""
    return {"type": "listItem", "content": [_make_paragraph(text, jira_base_url)]}


# A list marker is "- ", "* " or "<digits>. ", possibly preceded by spaces
# or tabs. Tabs are normalized to four spaces before the indent is measured.
_LIST_LINE_RE = re.compile(r"^(?P<indent>[ \t]*)(?P<marker>[-*]|\d+\.)\s+(?P<text>.*)$")


def _list_marker(line: str) -> tuple[int, str, str] | None:
    """Parse a markdown list line into (indent_columns, list_type, item_text).

    Returns None if the line is not a list item. ``indent_columns`` measures
    leading whitespace with tabs counted as four columns, matching the
    CommonMark convention closely enough for nesting decisions.
    """
    m = _LIST_LINE_RE.match(line)
    if m is None:
        return None
    indent_text = m.group("indent").replace("\t", "    ")
    list_type = "orderedList" if m.group("marker").endswith(".") else "bulletList"
    return len(indent_text), list_type, m.group("text")


def _parse_list_block(
    lines: list[str],
    start: int,
    end: int,
    jira_base_url: str = "",
) -> tuple[dict[str, Any], int]:
    """Parse a top-level list block (and any nested sublists) within ``[start, end)``.

    Uses an explicit stack instead of recursion so deeply nested lists
    cannot exceed Python's recursion limit, and scans blank lines at most
    once per gap so parsing stays linear-time.

    Blank lines between items are tolerated as long as the next non-blank
    line within ``end`` continues the list, keeping loose bullet and
    ordered lists as single ADF list nodes. Sibling child items whose
    indentation drifts inconsistently under the same parent are merged into
    one list node when they share the same list type.

    Returns the root ADF list node and the index of the first line after
    the list block.
    """
    first = _list_marker(lines[start])
    if first is None:
        return {"type": "bulletList", "content": []}, start
    _, root_type, root_text = first
    root_node: dict[str, Any] = {
        "type": root_type,
        "content": [_make_list_item(root_text, jira_base_url)],
    }
    stack: list[tuple[int, dict[str, Any]]] = [(0, root_node)]
    i = start + 1
    while i < end:
        j = i
        if not lines[j].strip():
            while j < end and not lines[j].strip():
                j += 1
            if j >= end:
                break
        marker = _list_marker(lines[j])
        if marker is None:
            break
        indent, list_type, item_text = marker
        if indent == 0 and list_type != root_type:
            break
        i = j + 1
        item = _make_list_item(item_text, jira_base_url)
        while len(stack) > 1 and stack[-1][0] > indent:
            stack.pop()
        top_indent, top_node = stack[-1]
        if top_indent == indent and top_node["type"] == list_type:
            top_node["content"].append(item)
            continue
        if top_indent == indent:
            # Different list type at the same non-zero indent: pop so the
            # new sibling list attaches to the enclosing parent item.
            stack.pop()
        parent_content: list[dict[str, Any]] = stack[-1][1]["content"][-1]["content"]
        if parent_content[-1]["type"] == list_type:
            child_list = parent_content[-1]
            child_list["content"].append(item)
        else:
            child_list = {"type": list_type, "content": [item]}
            parent_content.append(child_list)
        stack.append((indent, child_list))
    return root_node, i


def _make_task_item(
    text: str,
    checked: bool,
    local_id: str,
    jira_base_url: str = "",
) -> dict[str, Any]:
    """Create an ADF taskItem node."""
    return {
        "type": "taskItem",
        "attrs": {"localId": local_id, "state": "DONE" if checked else "TODO"},
        "content": _parse_inline_formatting(text, jira_base_url)
        or [{"type": "text", "text": text}],
    }


def markdown_to_adf(markdown_text: str, jira_base_url: str = "") -> dict[str, Any]:
    """Convert Markdown text to ADF (Atlassian Document Format) document.

    Implements a line-by-line parser that handles common Markdown constructs.
    Jira Cloud expand blocks can be written as
    ``{expand:Title}...{expand}``. No external dependencies required.

    Args:
        markdown_text: Markdown-formatted text to convert.
        jira_base_url: Jira base URL used to link bare issue keys.

    Returns:
        ADF document dict with version, type, and content keys.
    """
    doc: dict[str, Any] = {"version": 1, "type": "doc", "content": []}

    if not markdown_text:
        doc["content"].append({"type": "paragraph", "content": []})
        return doc

    lines = markdown_text.replace("\r\n", "\n").split("\n")
    scan = _BlockScan(lines)
    # Expand and panel blocks hold blocks of their own. Each open one is a
    # frame on this stack instead of a recursive call, so deep nesting
    # cannot exceed the recursion limit.
    frames = [_BlockFrame(doc["content"], 0, len(lines))]
    while frames:
        frame = frames[-1]
        inner_frame = _parse_blocks(lines, frame, scan, jira_base_url)
        if inner_frame is not None:
            frames.append(inner_frame)
            continue
        frames.pop()
        # Ensure at least one content node
        if not frame.content:
            frame.content.append({"type": "paragraph", "content": []})
    return doc


class _BlockFrame:
    """Lines ``start`` to ``end`` of a Markdown text, parsed into ``content``."""

    def __init__(self, content: list[dict[str, Any]], start: int, end: int) -> None:
        self.content = content
        self.start = start
        self.pos = start
        self.end = end

    def open_container(
        self, content: list[dict[str, Any]], opener: int, closes: list[int]
    ) -> "_BlockFrame":
        """Return the frame of the block that opens on line ``opener``.

        The block runs to its first closing line in this frame (``closes``
        gives the next closing line from each line), or to the frame's end.
        This frame resumes after the closing line.
        """
        close = min(closes[opener + 1], self.end)
        self.pos = min(close + 1, self.end)
        return _BlockFrame(content, opener + 1, close)


class _BlockScan:
    """Next closing line of an expand and of a panel block, from each line."""

    def __init__(self, lines: list[str]) -> None:
        self._lines = lines
        self._expand: list[int] | None = None
        self._panel: list[int] | None = None

    def _next(self, is_close: Callable[[str], bool]) -> list[int]:
        nxt = [len(self._lines)] * (len(self._lines) + 1)
        for k in range(len(self._lines) - 1, -1, -1):
            nxt[k] = k if is_close(self._lines[k]) else nxt[k + 1]
        return nxt

    @property
    def expand_close(self) -> list[int]:
        if self._expand is None:
            self._expand = self._next(
                lambda line: re.match(r"^\{expand\}\s*$", line) is not None
            )
        return self._expand

    @property
    def panel_close(self) -> list[int]:
        if self._panel is None:
            self._panel = self._next(lambda line: line.strip() == ":::")
        return self._panel


def _parse_blocks(
    lines: list[str], frame: _BlockFrame, scan: _BlockScan, jira_base_url: str
) -> _BlockFrame | None:
    """Parse the lines of ``frame`` into its content.

    Returns the frame of an expand or panel block that opens on the way,
    with ``frame.pos`` after it, or ``None`` at the end of ``frame``.
    """
    content = frame.content
    end = frame.end
    i = frame.pos
    while i < end:
        line = lines[i]

        # --- Expand/collapse block ({expand:Title}...{expand}) ---
        expand_match = re.match(r"^\{expand(?::(.+?))?\}\s*$", line)
        if expand_match:
            inner: list[dict[str, Any]] = []
            content.append(
                {
                    "type": "expand",
                    "attrs": {"title": expand_match.group(1) or ""},
                    "content": inner,
                }
            )
            return frame.open_container(inner, i, scan.expand_close)

        # --- Fenced code block ---
        if line.startswith("```"):
            info = line.lstrip("`")
            fence = line[: len(line) - len(info)]
            lang = info.strip()
            code_lines: list[str] = []
            i += 1
            while i < end:
                line = lines[i]
                i += 1
                if line.startswith(fence) and not line.lstrip("`").strip(" \t"):
                    break
                code_lines.append(line)
            cb: dict[str, Any] = {
                "type": "codeBlock",
                "attrs": {"language": lang} if lang else {},
                "content": [{"type": "text", "text": "\n".join(code_lines)}],
            }
            content.append(cb)
            continue

        # --- Horizontal rule ---
        stripped = line.strip()
        if stripped in ("---", "***", "___") or (
            len(stripped) >= 3
            and all(c == stripped[0] for c in stripped)
            and stripped[0] in "-*_"
        ):
            # Make sure it's not a list item like "- --"
            if not line.startswith("- ") and not line.startswith("* "):
                content.append({"type": "rule"})
                i += 1
                continue

        # --- Heading ---
        heading_match = re.match(r"^(#{1,6})\s+(.+)$", line)
        if heading_match:
            level = len(heading_match.group(1))
            text = heading_match.group(2)
            heading_node: dict[str, Any] = {
                "type": "heading",
                "attrs": {"level": level},
                "content": _parse_inline_formatting(text, jira_base_url),
            }
            content.append(heading_node)
            i += 1
            continue

        # --- Blockquote ---
        if line.startswith("> "):
            quote_lines: list[str] = []
            while i < end and lines[i].startswith("> "):
                quote_lines.append(lines[i][2:])
                i += 1
            bq_content = [_make_paragraph(ln, jira_base_url) for ln in quote_lines]
            content.append({"type": "blockquote", "content": bq_content})
            continue

        # --- Task list (- [ ] / - [x]) ---
        if re.match(r"^[-*]\s+\[[ xX]\]\s+", line):
            task_items: list[dict[str, Any]] = []
            task_counter = 0
            while i < end and re.match(r"^[-*]\s+\[[ xX]\]\s+", lines[i]):
                checked = bool(re.match(r"^[-*]\s+\[[xX]\]\s+", lines[i]))
                item_text = re.sub(r"^[-*]\s+\[[ xX]\]\s+", "", lines[i])
                task_counter += 1
                task_items.append(
                    _make_task_item(
                        item_text,
                        checked,
                        f"task-{id(content)}-{task_counter}",
                        jira_base_url,
                    )
                )
                i += 1
            content.append(
                {
                    "type": "taskList",
                    "attrs": {"localId": f"tasklist-{id(content)}-{i - frame.start}"},
                    "content": task_items,
                }
            )
            continue

        # --- Panel block ---
        panel_match = re.match(r"^:::(\w+)\s*$", line)
        if panel_match:
            panel_type = panel_match.group(1).lower()
            valid_panel_types = {"note", "info", "warning", "success", "error"}
            if panel_type in valid_panel_types:
                inner = []
                content.append(
                    {
                        "type": "panel",
                        "attrs": {"panelType": panel_type},
                        "content": inner,
                    }
                )
                return frame.open_container(inner, i, scan.panel_close)

        # --- List (ordered or unordered; nests and tolerates blank lines
        # between sibling items so loose lists don't fragment into one
        # list node per item) ---
        top_marker = _list_marker(line)
        if top_marker is not None and top_marker[0] == 0:
            list_node, i = _parse_list_block(lines, i, end, jira_base_url)
            content.append(list_node)
            continue

        # --- Table ---
        if line.startswith("|") and "|" in line[1:]:
            table_rows: list[str] = []
            while i < end and lines[i].startswith("|"):
                table_rows.append(lines[i])
                i += 1

            # Parse rows, skip separator (|---|---|). The delimiter row is the
            # second line of a table by definition, so only that line is
            # eligible: a later row of dash-only cells is data, and a single
            # "-" is a common way to write "not applicable".
            data_rows: list[list[str]] = []
            for row_index, row_line in enumerate(table_rows):
                cells = [c.replace(r"\|", "|") for c in table_cells(row_line)]
                if row_index == 1 and all(re.match(r"^:?-+:?$", c) for c in cells if c):
                    continue
                data_rows.append(cells)

            if data_rows:
                adf_rows: list[dict[str, Any]] = []
                for idx, cells in enumerate(data_rows):
                    cell_type = "tableHeader" if idx == 0 else "tableCell"
                    adf_cells = []
                    for cell_text in cells:
                        cell_content = _parse_inline_formatting(
                            cell_text, jira_base_url
                        )
                        if not cell_content:
                            cell_content = [{"type": "text", "text": ""}]
                        adf_cells.append(
                            {
                                "type": cell_type,
                                "content": [
                                    {"type": "paragraph", "content": cell_content}
                                ],
                            }
                        )
                    adf_rows.append({"type": "tableRow", "content": adf_cells})

                content.append(
                    {
                        "type": "table",
                        "attrs": {"isNumberColumnEnabled": False, "layout": "default"},
                        "content": adf_rows,
                    }
                )
            continue

        # --- Empty line (skip) ---
        if not stripped:
            i += 1
            continue

        # --- Paragraph (default) ---
        content.append(_make_paragraph(line, jira_base_url))
        i += 1

    frame.pos = end
    return None


def _adf_node_contains_media(node: dict[str, Any]) -> bool:
    """Return True when an ADF node contains media content."""
    if node.get("type") in _MEDIA_NODE_TYPES:
        return True

    content = node.get("content")
    if isinstance(content, list):
        return any(
            _adf_node_contains_media(child)
            for child in content
            if isinstance(child, dict)
        )

    return False


def extract_top_level_media_nodes(
    adf_document: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    """Extract top-level ADF nodes that contain media content."""
    if not isinstance(adf_document, dict):
        return []

    content = adf_document.get("content")
    if not isinstance(content, list):
        return []

    return [
        copy.deepcopy(node)
        for node in content
        if isinstance(node, dict) and _adf_node_contains_media(node)
    ]


def merge_adf_with_preserved_media(
    target_adf: dict[str, Any],
    source_adf: dict[str, Any] | None,
) -> dict[str, Any]:
    """Append existing media nodes from one ADF document into another.

    This is intentionally narrow: it preserves existing media-bearing blocks
    when a caller rewrites the surrounding description text, without attempting
    to merge all prior formatting or layout.
    """
    preserved_media = extract_top_level_media_nodes(source_adf)
    if not preserved_media:
        return target_adf

    merged = copy.deepcopy(target_adf)
    content = merged.get("content")
    if not isinstance(content, list):
        content = []
        merged["content"] = content

    existing_signatures = {
        json.dumps(node, sort_keys=True, separators=(",", ":"))
        for node in extract_top_level_media_nodes(merged)
    }
    for media_node in preserved_media:
        signature = json.dumps(media_node, sort_keys=True, separators=(",", ":"))
        if signature in existing_signatures:
            continue
        content.append(media_node)
        existing_signatures.add(signature)

    return merged


def adf_to_text(adf_content: dict | list | str | None) -> str | None:
    """
    Convert Atlassian Document Format (ADF) content to plain text.

    ADF is Jira Cloud's rich text format returned for fields like description.
    This function extracts text content from the ADF structure.

    Args:
        adf_content: ADF document (dict), content list, string, or None

    Returns:
        Plain text string or None if no content
    """
    node = _adf_text_source(adf_content)
    if not _adf_is_composite(node):
        return _adf_leaf_text(node)
    return "".join(_adf_text_pieces(node)) or None


#: ADF node types whose text does not depend on their content.
_ADF_LEAF_TYPES = frozenset(
    {"text", "hardBreak", "mention", "emoji", "date", "status", "inlineCard"}
)


def _is_leaf_type(node_type: Any) -> bool:
    """Whether ``node_type`` is in ``_ADF_LEAF_TYPES``; any value may come in."""
    return isinstance(node_type, str) and node_type in _ADF_LEAF_TYPES


def _adf_text_source(node: Any) -> Any:
    """Follow nodes whose text is their content's text, as far as they go."""
    while (
        isinstance(node, dict)
        and not _is_leaf_type(node.get("type"))
        and node.get("type") != "codeBlock"
        and node.get("content")
    ):
        node = node["content"]
    return node


def _adf_is_composite(node: Any) -> bool:
    """Whether ``node`` (from ``_adf_text_source``) is built from other nodes."""
    return isinstance(node, list) or (
        isinstance(node, dict) and node.get("type") == "codeBlock"
    )


class _Piece(str):
    """Text written as is when it comes off the ``_adf_text_pieces`` stack."""


class _ItemEnd(int):
    """End of a list item: the length the pieces had when the item began."""


_LIST_END = object()


def _adf_text_pieces(root: Any) -> list[str]:
    """Return the text of a list or codeBlock node as pieces to join.

    The walk keeps an explicit stack: deeply nested content (a list inside
    a list, many levels down) exceeded the recursion limit. Each piece is
    written once, so deep content is not copied again at every level. A list
    joins the non-empty texts of its items with newlines: the newline goes
    out before each item after the first item with text, and is taken back
    when the item has none.
    """
    pieces: list[str] = []
    stack: list[Any] = [root]
    # For each open list: whether one of its items had text, and a text
    # that is not a str (the recursive walk's join raised TypeError for it
    # once the list's items were done).
    started: list[bool] = []
    not_str: list[Any] = []
    while stack:
        entry = stack.pop()
        if isinstance(entry, _Piece):
            pieces.append(str(entry))
        elif isinstance(entry, _ItemEnd):
            if len(pieces) > entry:
                started[-1] = True
            elif started[-1]:
                pieces.pop()
        elif entry is _LIST_END:
            started.pop()
            if (value := not_str.pop()) is not None:
                "\n".join([value])
        elif isinstance(entry, list):
            started.append(False)
            not_str.append(None)
            stack.append(_LIST_END)
            for item in reversed(entry):
                stack.append(_ListItem(item))
        elif isinstance(entry, _ListItem):
            if started[-1]:
                pieces.append("\n")
            stack.append(_ItemEnd(len(pieces)))
            text = _push_text(stack, pieces, entry.node)
            if text is not None and not isinstance(text, str) and not_str[-1] is None:
                not_str[-1] = text
        else:  # a codeBlock
            code = _adf_text_source(entry.get("content", []))
            if _adf_is_composite(code):
                stack.append(_Piece("\n```"))
                stack.append(code)
                pieces.append("```\n")
            else:
                pieces.append(f"```\n{_adf_leaf_text(code) or ''}\n```")
    return pieces


class _ListItem:
    """A list item on the ``_adf_text_pieces`` stack."""

    __slots__ = ("node",)

    def __init__(self, node: Any) -> None:
        self.node = node


def _push_text(stack: list[Any], pieces: list[str], node: Any) -> Any:
    """Write a leaf's text now and return it, or push a composite node."""
    node = _adf_text_source(node)
    if _adf_is_composite(node):
        stack.append(node)
        return None
    if text := _adf_leaf_text(node):
        pieces.append(text)
        return text
    return None


def _adf_leaf_text(node: Any) -> Any:
    """Text of a node that is not built from other nodes (see above)."""
    if isinstance(node, str):
        return node
    if not isinstance(node, dict):
        return None

    # Check if this is a text node
    if node.get("type") == "text":
        return node.get("text", "")

    # Check if this is a hardBreak node
    if node.get("type") == "hardBreak":
        return "\n"

    # Check if this is a mention node
    if node.get("type") == "mention":
        attrs = node.get("attrs", {})
        return attrs.get("text") or f"@{attrs.get('id', 'unknown')}"

    # Check if this is an emoji node
    if node.get("type") == "emoji":
        attrs = node.get("attrs", {})
        return attrs.get("text") or attrs.get("shortName", "")

    # Check if this is a date node
    if node.get("type") == "date":
        attrs = node.get("attrs", {})
        timestamp = attrs.get("timestamp")
        if timestamp:
            try:
                dt = datetime.fromtimestamp(int(timestamp) / 1000, tz=timezone.utc)
                return dt.strftime("%Y-%m-%d")
            except (ValueError, OSError, TypeError, OverflowError):
                return str(timestamp)
        return ""

    # Check if this is a status node
    if node.get("type") == "status":
        attrs = node.get("attrs", {})
        return f"[{attrs.get('text', '')}]"

    # Check if this is an inlineCard node
    if node.get("type") == "inlineCard":
        attrs = node.get("attrs", {})
        url = attrs.get("url")
        if url:
            return url
        data = attrs.get("data", {})
        return data.get("url") or data.get("name", "")

    return None


_ATOM_INLINE_TYPES = frozenset({"mention", "emoji", "date", "status", "inlineCard"})
_MARK_DELIMITERS = {"strong": "**", "em": "*", "strike": "~~"}
_LIST_TYPES = frozenset({"bulletList", "orderedList", "taskList"})


def _code_span(text: str) -> str:
    """Wrap text in a code span with a fence longer than any backtick run in it."""
    longest = max((len(run) for run in re.findall(r"`+", text)), default=0)
    fence = "`" * (longest + 1)
    if text.startswith("`") or text.endswith("`"):
        text = f" {text} "
    return f"{fence}{text}{fence}"


def _wrap_delimiter(text: str, delimiter: str) -> str:
    """Wrap text in an emphasis delimiter, keeping edge whitespace outside."""
    stripped = text.strip()
    if not stripped:
        return text
    leading = text[: len(text) - len(text.lstrip())]
    trailing = text[len(text.rstrip()) :]
    return f"{leading}{delimiter}{stripped}{delimiter}{trailing}"


def _link_href(node: dict[str, Any]) -> str | None:
    """Return the href of a text node's link mark, if it has one."""
    for mark in node.get("marks") or []:
        if mark.get("type") == "link":
            href = (mark.get("attrs") or {}).get("href")
            return str(href) if href else None
    return None


def _render_text_node(node: dict[str, Any]) -> str:
    """Render one ADF text node with its non-link marks as Markdown."""
    text = node.get("text", "")
    if not text:
        return ""
    mark_types = [mark.get("type") for mark in node.get("marks") or []]
    if "code" in mark_types:
        text = _code_span(text)
    for mark_type, delimiter in _MARK_DELIMITERS.items():
        if mark_type in mark_types:
            text = _wrap_delimiter(text, delimiter)
    return text


def _render_mention(node: dict[str, Any]) -> str:
    """Render a mention in the syntax ``markdown_to_adf`` reads back."""
    attrs = node.get("attrs") or {}
    account = attrs.get("id")
    if not isinstance(account, str) or not re.fullmatch(r"[\w:.-]+", account):
        return adf_to_text(node) or ""
    name = str(attrs.get("text") or "").removeprefix("@")
    if name and not any(ch in name for ch in "]\r\n\x00"):
        return f"@[{name}](accountid:{account})"
    return f"[~accountid:{account}]"


def _render_inline_node(node: dict[str, Any]) -> str:
    """Render one non-text inline ADF node as Markdown."""
    node_type = node.get("type")
    if node_type == "hardBreak":
        return "\n"
    if node_type == "mention":
        return _render_mention(node)
    if node_type in _ATOM_INLINE_TYPES:
        return adf_to_text(node) or ""
    content = node.get("content")
    if isinstance(content, list):
        return _render_inline(content)
    return ""


def _render_inline(nodes: list[Any]) -> str:
    """Render a list of inline ADF nodes as Markdown.

    Consecutive text nodes that share a link render as one ``[label](href)``,
    even when the label mixes styles.
    """
    parts: list[str] = []
    i = 0
    while i < len(nodes):
        node = nodes[i]
        if not isinstance(node, dict):
            i += 1
            continue
        if node.get("type") != "text":
            parts.append(_render_inline_node(node))
            i += 1
            continue
        href = _link_href(node)
        if href is None:
            parts.append(_render_text_node(node))
            i += 1
            continue
        label_parts: list[str] = []
        while (
            i < len(nodes)
            and isinstance(nodes[i], dict)
            and nodes[i].get("type") == "text"
            and _link_href(nodes[i]) == href
        ):
            label_parts.append(_render_text_node(nodes[i]))
            i += 1
        label = "".join(label_parts)
        if "]" in label:
            # `markdown_to_adf` doesn't read backslash escapes, and a `]`
            # closes the label. Plain text is unchanged by a read and edit.
            parts.append(f"{label} ({href})")
            continue
        destination = href.replace("(", "%28").replace(")", "%29")
        parts.append(f"[{label}]({destination})")
    return "".join(parts)


def _indent(text: str, prefix: str) -> str:
    """Prefix every non-empty line of text."""
    return "\n".join(f"{prefix}{line}" if line else line for line in text.split("\n"))


def _render_list_item(item: dict[str, Any], marker: str) -> str:
    """Render a list item, indenting its continuation under the marker.

    A blank line separates paragraphs inside the item. A nested list follows
    the line before it directly.
    """
    body = ""
    for child in item.get("content") or []:
        if not isinstance(child, dict):
            continue
        block = _render_block(child)
        if not block:
            continue
        if body:
            nested = child.get("type") in _LIST_TYPES
            body += "\n" if nested else "\n\n"
        body += block
    continuation = " " * len(marker)
    lines = body.split("\n")
    rest = _indent("\n".join(lines[1:]), continuation) if len(lines) > 1 else ""
    first = f"{marker}{lines[0]}".rstrip()
    return f"{first}\n{rest}" if rest else first


def _render_list(node: dict[str, Any]) -> str:
    """Render a bulletList, orderedList or taskList node as Markdown."""
    node_type = node.get("type")
    items = [item for item in node.get("content") or [] if isinstance(item, dict)]
    rendered: list[str] = []
    if node_type == "orderedList":
        start = (node.get("attrs") or {}).get("order", 1)
        number = start if isinstance(start, int) else 1
        for item in items:
            rendered.append(_render_list_item(item, f"{number}. "))
            number += 1
    elif node_type == "taskList":
        for item in items:
            if item.get("type") == "taskList":
                rendered.append(_indent(_render_list(item), "  "))
                continue
            done = (item.get("attrs") or {}).get("state") == "DONE"
            checkbox = "[x]" if done else "[ ]"
            label = _render_inline(item.get("content") or [])
            rendered.append(f"- {checkbox} {label}".rstrip())
    else:
        for item in items:
            rendered.append(_render_list_item(item, "- "))
    return "\n".join(rendered)


def _render_table(node: dict[str, Any]) -> str:
    """Render an ADF table as a GitHub-flavored Markdown table."""
    rows: list[list[str]] = []
    for row in node.get("content") or []:
        if not isinstance(row, dict):
            continue
        cells: list[str] = []
        for cell in row.get("content") or []:
            if not isinstance(cell, dict):
                continue
            text = _render_blocks(cell.get("content") or [], tight=True)
            cells.append(text.replace("|", "\\|").replace("\n", " ").strip())
        rows.append(cells)
    if not rows:
        return ""
    width = max(len(cells) for cells in rows)
    lines: list[str] = []
    for index, cells in enumerate(rows):
        padded = cells + [""] * (width - len(cells))
        lines.append("| " + " | ".join(padded) + " |")
        if index == 0:
            lines.append("|" + "|".join([" --- "] * width) + "|")
    return "\n".join(lines)


def _render_code_block(node: dict[str, Any]) -> str:
    """Render a codeBlock node as a fenced Markdown code block."""
    code = "".join(
        child.get("text", "")
        for child in node.get("content") or []
        if isinstance(child, dict)
    )
    language = (node.get("attrs") or {}).get("language") or ""
    longest = max((len(run) for run in re.findall(r"`{3,}", code)), default=2)
    fence = "`" * (longest + 1)
    return f"{fence}{language}\n{code}\n{fence}"


def _render_block(node: dict[str, Any]) -> str:
    """Render one block-level ADF node as Markdown."""
    node_type = node.get("type")
    content = node.get("content") or []
    attrs = node.get("attrs") or {}

    if node_type == "paragraph":
        return _render_inline(content)
    if node_type == "heading":
        level = attrs.get("level", 1)
        level = level if isinstance(level, int) and 1 <= level <= 6 else 1
        return f"{'#' * level} {_render_inline(content)}"
    if node_type in _LIST_TYPES:
        return _render_list(node)
    if node_type == "codeBlock":
        return _render_code_block(node)
    if node_type == "blockquote":
        inner = _render_blocks(content)
        return "\n".join(f"> {line}" if line else ">" for line in inner.split("\n"))
    if node_type == "rule":
        return "---"
    if node_type == "table":
        return _render_table(node)
    if node_type == "panel":
        panel_type = attrs.get("panelType") or "info"
        return f":::{panel_type}\n{_render_blocks(content)}\n:::"
    if node_type in ("expand", "nestedExpand"):
        title = attrs.get("title") or ""
        header = f"{{expand:{title}}}" if title else "{expand}"
        return f"{header}\n{_render_blocks(content)}\n{{expand}}"
    if node_type in ("blockCard", "embedCard"):
        url = attrs.get("url")
        return str(url) if url else ""
    if node_type == "text" or node_type in _ATOM_INLINE_TYPES:
        return _render_inline([node])
    if isinstance(content, list) and content:
        return _render_blocks(content)
    return ""


def _render_blocks(nodes: list[Any], tight: bool = False) -> str:
    """Render a list of block-level ADF nodes, separated by blank lines.

    Args:
        nodes: ADF block nodes.
        tight: Separate blocks with one newline, as inside list items and
            table cells.
    """
    separator = "\n" if tight else "\n\n"
    rendered = (_render_block(node) for node in nodes if isinstance(node, dict))
    return separator.join(block for block in rendered if block)


def adf_to_markdown(adf_content: dict | list | str | None) -> str | None:
    """Convert Atlassian Document Format (ADF) content to Markdown.

    Unlike :func:`adf_to_text`, this keeps inline marks (code, bold, italic,
    strikethrough, links) and block structure (headings, lists, code blocks,
    quotes, tables). The output keeps text exactly as stored, without
    escaping. Don't run it through the Jira wiki markup converter: that
    converter reads ``_``, ``+`` and ``~`` in identifiers as formatting.

    Args:
        adf_content: ADF document (dict), content list, string, or None

    Returns:
        Markdown string, or None if there is no content
    """
    if adf_content is None:
        return None
    if isinstance(adf_content, str):
        return adf_content
    if not isinstance(adf_content, list | dict):
        return None
    try:
        if isinstance(adf_content, list):
            markdown = _render_blocks(adf_content)
        elif adf_content.get("type") == "doc":
            markdown = _render_blocks(adf_content.get("content") or [])
        else:
            markdown = _render_block(adf_content)
    except Exception:
        # Deep nesting (RecursionError) or a malformed node must not fail the
        # whole read. `adf_to_text` walks with an explicit stack and accepts
        # odd nodes. Its output has no marks.
        return adf_to_text(adf_content)
    markdown = markdown.strip("\n")
    return markdown or None
