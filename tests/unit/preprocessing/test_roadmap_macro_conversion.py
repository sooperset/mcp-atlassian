"""Tests for Confluence Roadmap Planner macro to Markdown table conversion."""

import json
import urllib.parse

from mcp_atlassian.preprocessing.base import BasePreprocessor


def _make_roadmap_macro(data: dict) -> str:
    encoded = urllib.parse.quote(json.dumps(data))
    return (
        '<ac:structured-macro ac:name="roadmap">'
        f'<ac:parameter ac:name="source">{encoded}</ac:parameter>'
        "</ac:structured-macro>"
    )


ROADMAP_DATA = {
    "title": "Q3 Plan",
    "timeline": {
        "startDate": "2024-07-01",
        "endDate": "2024-09-30",
        "displayOption": "Month",
    },
    "lanes": [
        {
            "title": "Backend",
            "bars": [
                {
                    "title": "API v2",
                    "startDate": "2024-07-01",
                    "duration": 2,
                    "description": "REST rewrite",
                },
                {
                    "title": "Auth service",
                    "startDate": "2024-07-15",
                    "duration": 1,
                    "description": "",
                },
            ],
        },
        {
            "title": "Frontend",
            "bars": [
                {
                    "title": "Dashboard",
                    "startDate": "2024-08-01",
                    "duration": 3,
                    "description": "New UI",
                }
            ],
        },
    ],
    "markers": [
        {"markerDate": "2024-09-01", "title": "Beta release"},
    ],
}


ROADMAP_MACRO = _make_roadmap_macro(ROADMAP_DATA)


def _convert(html: str) -> str:
    preprocessor = BasePreprocessor(base_url="https://confluence.example.com")
    return preprocessor.process_html_content(html)[1]


def test_roadmap_macro_exact_markdown():
    assert _convert(ROADMAP_MACRO) == (
        "**Q3 Plan** (2024-07-01 to 2024-09-30)\n"
        "\n"
        "| Lane | Item | Start | Duration (months) | Description |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| Backend | API v2 | 2024-07-01 | 2 | REST rewrite |\n"
        "| Backend | Auth service | 2024-07-15 | 1 |  |\n"
        "| Frontend | Dashboard | 2024-08-01 | 3 | New UI |\n"
        "\n"
        "Markers:\n"
        "\n"
        "* 2024-09-01: Beta release"
    )


def test_roadmap_macro_no_encoded_json_in_output():
    markdown = _convert(ROADMAP_MACRO)
    assert "%7B" not in markdown
    assert "%22" not in markdown


def test_roadmap_macro_keeps_markdown_syntax_and_escapes_text():
    data = {
        "title": "Plan",
        "timeline": {
            "startDate": "2024-01-01T00:00:00Z",
            "endDate": "2024-12-31T00:00:00Z",
            "displayOption": "Month",
        },
        "lanes": [
            {
                "title": "Lane|A",
                "bars": [
                    {
                        "title": "snake_case *bar*",
                        "startDate": "2024-01-01T09:30:00Z",
                        "duration": 1,
                        "description": "line one\nline|two",
                    }
                ],
            }
        ],
    }
    assert _convert(_make_roadmap_macro(data)) == (
        "**Plan** (2024-01-01 to 2024-12-31)\n"
        "\n"
        "| Lane | Item | Start | Duration (months) | Description |\n"
        "| --- | --- | --- | --- | --- |\n"
        "| Lane\\|A | snake\\_case \\*bar\\* | 2024-01-01 | 1 "
        "| line one line\\|two |"
    )


def test_roadmap_macro_without_title_or_bars():
    data = {"timeline": {"displayOption": ""}}
    assert _convert(_make_roadmap_macro(data)) == (
        "**Roadmap** ( to )\n"
        "\n"
        "| Lane | Item | Start | Duration (units) | Description |\n"
        "| --- | --- | --- | --- | --- |"
    )


def test_roadmap_macro_fallback_on_bad_source():
    bad_macro = (
        '<ac:structured-macro ac:name="roadmap">'
        '<ac:parameter ac:name="source">not-valid-json-or-encoded</ac:parameter>'
        "</ac:structured-macro>"
    )
    assert _convert(f"<p>a</p>{bad_macro}<p>b</p>") == "a\n\n[roadmap macro]\n\nb"


def test_roadmap_macro_fallback_on_missing_source():
    no_source = '<ac:structured-macro ac:name="roadmap"></ac:structured-macro>'
    assert _convert(no_source) == "[roadmap macro]"


def test_roadmap_macro_fallback_on_non_object_source():
    macro = _make_roadmap_macro([1, 2])
    assert _convert(macro) == "[roadmap macro]"


def test_roadmap_macro_html_output_unmodified():
    """HTML output keeps the original storage-format macro intact."""
    preprocessor = BasePreprocessor(base_url="https://confluence.example.com")
    html, _ = preprocessor.process_html_content(ROADMAP_MACRO)
    assert 'ac:name="roadmap"' in html


def test_roadmap_macro_surrounding_content_preserved():
    markdown = _convert(f"<p>Before</p>{ROADMAP_MACRO}<p>After</p>")
    assert markdown.startswith("Before\n\n**Q3 Plan** (2024-07-01 to 2024-09-30)\n")
    assert markdown.endswith("* 2024-09-01: Beta release\n\nAfter")
