"""Confluence Cloud request parameters, cursor limits and error reporting."""

from typing import Any
from unittest.mock import Mock, call

import pytest
import requests

from mcp_atlassian.confluence import v2_adapter
from mcp_atlassian.confluence.v2_adapter import ConfluenceV2Adapter
from mcp_atlassian.utils.truncation import is_truncated, more_certainly_exist

BASE = "https://example.atlassian.net/wiki"
API = f"{BASE}/api/v2"


def _response(**data: Any) -> Mock:
    response = Mock(spec=requests.Response, links={})
    response.json.return_value = data
    return response


@pytest.fixture
def session() -> Mock:
    return Mock(spec=requests.Session)


@pytest.fixture
def adapter(session: Mock) -> ConfluenceV2Adapter:
    return ConfluenceV2Adapter(session=session, base_url=BASE)


@pytest.mark.parametrize(
    ("method", "resource"),
    [("get_footer_comments", "footer comments"), ("get_page_labels", "labels")],
)
def test_http_error_without_response_preserves_cause(
    adapter: ConfluenceV2Adapter, session: Mock, method: str, resource: str
) -> None:
    error = requests.HTTPError("no response")
    session.get.side_effect = error
    message = f"Failed to get {resource} for page '37'"
    with pytest.raises(ValueError, match=message) as exc:
        getattr(adapter, method)("37")
    assert exc.value.__cause__ is error


def test_attachment_timeout_identifies_the_page(
    adapter: ConfluenceV2Adapter, session: Mock
) -> None:
    error = requests.Timeout("timed out")
    session.get.side_effect = error
    message = "Failed to get attachments for page '23'"
    with pytest.raises(ValueError, match=message) as exc:
        adapter.get_page_attachments("23")
    assert exc.value.__cause__ is error


def test_footer_comment_requires_a_destination(
    adapter: ConfluenceV2Adapter, session: Mock
) -> None:
    message = "Either page_id or parent_comment_id must be provided"
    with pytest.raises(ValueError, match=f"^{message}$"):
        adapter.create_footer_comment(body="Reply")
    session.post.assert_not_called()


def test_attachment_request_keeps_offset_and_filename(
    adapter: ConfluenceV2Adapter, session: Mock
) -> None:
    session.get.return_value = _response(results=[])
    adapter.get_page_attachments("23", start=40, limit=20, filename="notes.pdf")
    session.get.assert_called_once_with(
        f"{API}/pages/23/attachments",
        params={"start": 40, "limit": 20, "filename": "notes.pdf"},
    )


def test_direct_children_request_keeps_cursor_and_limit(
    adapter: ConfluenceV2Adapter, session: Mock
) -> None:
    session.get.return_value = _response(results=[])
    adapter.get_page_direct_children("23", limit=11, cursor="next")
    session.get.assert_called_once_with(
        f"{API}/pages/23/direct-children", params={"limit": 11, "cursor": "next"}
    )


def test_ancestor_request_uses_full_page_size(
    adapter: ConfluenceV2Adapter, session: Mock
) -> None:
    session.get.return_value = _response(results=[])
    adapter.get_page_ancestors("23")
    session.get.assert_called_once_with(
        f"{API}/pages/23/ancestors", params={"limit": 250}
    )


def test_title_lookup_requests_one_current_page(
    adapter: ConfluenceV2Adapter, session: Mock
) -> None:
    session.get.side_effect = [
        _response(results=[{"id": "8", "key": "OPS"}]),
        _response(results=[]),
    ]
    assert adapter.get_page_by_title("OPS", "Runbook") is None
    session.get.assert_called_with(
        f"{API}/pages",
        params={
            "space-id": "8",
            "title": "Runbook",
            "status": "current",
            "body-format": "storage",
            "limit": 1,
        },
    )


def test_space_pages_cap_the_offset_plus_limit_and_request_storage(
    adapter: ConfluenceV2Adapter, session: Mock
) -> None:
    session.get.side_effect = [
        _response(results=[{"id": "8", "key": "OPS"}]),
        _response(results=[]),
        _response(key="OPS"),
    ]
    adapter.get_space_pages("OPS", start=240, limit=20)
    session.get.assert_any_call(
        f"{API}/spaces/8/pages", params={"body-format": "storage", "limit": 250}
    )


def test_spaces_include_the_last_permitted_batch(
    adapter: ConfluenceV2Adapter, session: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(v2_adapter, "MAX_CURSOR_PAGES", 2)
    session.get.side_effect = [
        _response(results=[{"key": "OPS"}], _links={"next": "?cursor=b"}),
        _response(results=[{"key": "DOCS"}], _links={"next": "?cursor=c"}),
    ]
    listing = adapter.get_spaces(limit=300)
    assert [space["key"] for space in listing["results"]] == ["OPS", "DOCS"]
    assert listing["_links"]["next"] == "/rest/api/space?start=2&limit=300"
    assert session.get.call_args_list == [
        call(f"{API}/spaces", params={"limit": 250}),
        call(f"{API}/spaces", params={"limit": 250, "cursor": "b"}),
    ]


def test_cursor_read_keeps_exactly_one_page_at_a_one_page_limit(
    adapter: ConfluenceV2Adapter, session: Mock
) -> None:
    session.get.side_effect = [
        _response(results=[{"id": "8"}], _links={"next": "?cursor=b"}),
        _response(results=[{"id": "9"}]),
    ]
    result = adapter._get_all_cursor_results(
        f"{API}/pages/23/labels", params={"limit": 1}, max_pages=1
    )
    assert result == [{"id": "8"}]
    assert is_truncated(result) and not more_certainly_exist(result)
    session.get.assert_called_once()


def test_update_increments_version_and_uses_the_saved_space(
    adapter: ConfluenceV2Adapter, session: Mock
) -> None:
    session.get.side_effect = [
        _response(spaceId="1", version={"number": 6}),
        _response(key="OLD"),
        _response(key="NEW"),
    ]
    session.put.return_value = _response(id="23", spaceId="2", version={"number": 7})
    saved = adapter.update_page("23", "Runbook", "<p>Edited</p>")
    assert session.put.call_args.kwargs["json"]["version"]["number"] == 7
    assert saved["space"]["id"] == "2"
    assert saved["space"]["key"] == "NEW"


def test_version_list_preserves_numbers_and_order(
    adapter: ConfluenceV2Adapter, session: Mock
) -> None:
    versions = [{"number": 7, "message": "New"}, {"number": 6, "message": "Old"}]
    session.get.return_value = _response(results=versions)
    assert adapter.get_page_versions_list("23") == versions
