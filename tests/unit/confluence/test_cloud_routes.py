"""Cloud must never depend on retired content or space endpoints."""

import json
from typing import Any, Literal
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

import pytest
from requests import HTTPError, Response

from mcp_atlassian.confluence import ConfluenceConfig, ConfluenceFetcher
from mcp_atlassian.exceptions import (
    MCPAtlassianAuthenticationError,
    ScopeViolationError,
)

Auth = Literal["basic", "pat", "oauth", "scoped"]
SITE = "https://example.atlassian.net"
GATEWAY = "https://api.atlassian.com/ex/confluence/test"


@pytest.fixture(params=["basic", "pat", "oauth", "scoped"])
def auth(request: pytest.FixtureRequest) -> Auth:
    return request.param


def client(auth: Auth, url: str) -> ConfluenceFetcher:
    cloud = url.startswith(SITE)
    config = ConfluenceConfig(
        url=url,
        auth_type="basic" if auth == "scoped" else auth,
        cloud_id="test" if auth == "scoped" else None,
        username="u",
        api_token="t",
        personal_token="p",
        oauth_config=MagicMock(
            is_data_center=not cloud, cloud_id="test" if cloud else None
        ),
        spaces_filter="DOC",
    )
    with (
        patch(
            "mcp_atlassian.confluence.client.configure_oauth_session", return_value=True
        ),
        patch.object(ConfluenceFetcher, "_validate_authentication"),
    ):
        return ConfluenceFetcher(config=config)


@pytest.mark.parametrize("suffix", ["", "/wiki", "/wiki/"])
def test_cloud_routes(
    auth: Auth, suffix: str, caplog: pytest.LogCaptureFixture
) -> None:
    fetcher = client(auth, SITE + suffix)
    base = {"oauth": GATEWAY, "scoped": GATEWAY + "/wiki"}.get(auth, SITE + "/wiki")
    assert fetcher.config.url == SITE + suffix
    assert fetcher.confluence.url.rstrip("/") == base
    seen: list[tuple[str, str]] = []
    writes = []
    queries = []
    space = {"id": "5", "key": "DOC", "name": "Documents"}
    page = {
        "id": "1",
        "status": "current",
        "spaceId": "5",
        "title": "Title",
        "version": {"number": 2},
        "body": {"storage": {"value": "<p>Text</p>"}},
        "createdAt": "2025-01-01T00:00:00Z",
    }

    def request(method: str, url: str, **kwargs: Any) -> Response:
        path = url.removeprefix(base + "/api/v2/")
        seen.append((method.upper(), path))
        if method.upper() == "GET":
            queries.append((path, kwargs.get("params") or {}))
        response = Response()
        response.status_code = 200
        data: Any = {"results": []}
        if "/rest/api/" in url:
            response.status_code = 410
        elif method.upper() == "PUT":
            writes.append(kwargs["json"])
            data = {**page, "version": {"number": 3}}
        elif writes and method.upper() == "GET":
            response.status_code = 503
        elif path == "spaces":
            data = {"results": [space]}
        elif path == "spaces/5":
            data = space
        elif path == "pages/1/ancestors":
            data = {"results": [{"id": "8", "type": "page"}]}
        elif path == "pages/8":
            data = {**page, "id": "8", "title": "Parent"}
        elif path == "pages/1":
            data = page
        elif path == "pages" and method.upper() == "POST":
            data = page
        elif path in ("pages", "spaces/5/pages"):
            data = {"results": [page]}
        elif path == "pages/1/labels":
            data = {"results": [{"id": "4", "name": "guide"}]}
        elif path == "pages/1/attachments":
            data = {
                "results": [
                    {"id": "att1", "title": "image.png", "mediaType": "image/png"}
                ]
            }
        elif path == "pages/1/properties":
            data = {
                "results": [
                    {"key": "content-appearance-published", "value": "full-width"}
                ]
            }
        elif path == "footer-comments":
            data = {"id": "7", "pageId": "1", "body": page["body"]}
        response._content = json.dumps(data).encode()
        response.raise_for_status()
        return response

    with patch.object(fetcher.confluence._session, "request", side_effect=request):
        fetcher._validate_authentication()
        fetcher.ensure_content_allowed("1")
        space["key"] = "OTHER"
        with pytest.raises(ScopeViolationError):
            fetcher.ensure_content_allowed("1")
        space["key"] = "DOC"
        result = fetcher.get_page_content("1", convert_to_markdown=False)
        assert result.space and result.space.name == "Documents"
        assert result.content == "<p>Text</p>"
        assert result.page_width == "full-width"
        assert result.created == page["createdAt"]
        assert result.attachments[0].id == "att1"
        assert result.url == SITE + "/wiki/spaces/DOC/pages/1"
        assert fetcher.get_page_by_title("DOC", "Title").id == "1"
        assert fetcher.get_space_pages("DOC")[0].id == "1"
        assert fetcher.create_page("DOC", "Title", "Text").id == "1"
        assert fetcher.get_page_history("1", 2).version.number == 2
        assert fetcher.get_page_ancestors("1")[0].title == "Parent"
        fetcher.get_page_children("1")
        fetcher.get_page_comments("1")
        assert fetcher.add_comment("1", "Text") is not None
        assert fetcher.get_page_labels("1")[0].label == "guide"
        assert fetcher.get_content_attachments("1")["success"]
        assert fetcher.get_spaces()["results"]
        assert fetcher.delete_page("9")
        updated = fetcher.update_page(
            "1", "Title", "Text", parent_id="8", is_minor_edit=True
        )
        assert updated.version.number == 3
        assert updated.space and updated.space.key == "DOC"
        assert len(writes) == 1 and writes[0]["parentId"] == "8"
        assert "is_minor_edit" in caplog.text
        assert "refresh failed" in caplog.text
        with pytest.raises(ScopeViolationError):
            fetcher.ensure_content_allowed("1")
    assert all("/rest/api/" not in path for _, path in seen)
    assert ("pages/1", {"version": 2, "body-format": "storage"}) in queries
    assert any(
        path == "pages"
        and params.get("space-id") == "5"
        and params.get("title") == "Title"
        for path, params in queries
    )
    assert {
        ("GET", p)
        for p in (
            "spaces",
            "pages",
            "pages/1",
            "pages/1/direct-children",
            "pages/1/footer-comments",
            "pages/1/labels",
            "pages/1/attachments",
        )
    } <= set(seen)
    assert {
        ("POST", "pages"),
        ("POST", "footer-comments"),
        ("DELETE", "pages/9"),
    } <= set(seen)


@pytest.mark.parametrize("parent_id", ["8", None])
def test_cloud_page_includes_its_parent(auth: Auth, parent_id: str | None) -> None:
    """Cloud sends the parent with the page. A top-level page has none (#1131)."""
    fetcher = client(auth, SITE)
    space = {"id": "5", "key": "DOC", "name": "Documents"}
    page = {
        "id": "1",
        "title": "Title",
        "spaceId": "5",
        "parentId": parent_id,
        "version": {"number": 1},
        "body": {"storage": {"value": "<p>Text</p>"}},
    }
    replies = {
        "spaces": {"results": [space]},
        "spaces/5": space,
        "pages": {"results": [page]},
        "pages/1": page,
    }

    def get(url: str, **kwargs: Any) -> MagicMock:
        path = url.split("/api/v2/")[1]
        return MagicMock(json=lambda: replies.get(path, {"results": []}))

    with patch.object(fetcher.confluence._session, "get", side_effect=get):
        by_id = fetcher.get_page_content("1", convert_to_markdown=False)
        by_title = fetcher.get_page_by_title("DOC", "Title", convert_to_markdown=False)

    assert by_title is not None
    for result in (by_id, by_title):
        assert result.to_simplified_dict().get("parent_id") == parent_id


def test_scoped_token_v2_without_site_url() -> None:
    """The v2 adapter needs only the Cloud ID, and no link names the gateway."""
    fetcher = client("scoped", "")
    page = {"id": "1", "title": "Title", "spaceId": "5", "version": {"number": 1}}
    with patch.object(fetcher.confluence._session, "get") as get:
        get.return_value.json.return_value = {**page, "key": "DOC", "results": []}
        result = fetcher.get_page_content("1", convert_to_markdown=False)
    assert get.call_args_list
    for call in get.call_args_list:
        assert call.args[0].startswith(GATEWAY + "/wiki/api/v2/")
    assert "api.atlassian.com" not in (result.url or "")


def test_server_routes(auth: Auth) -> None:
    fetcher = client(auth, "https://example.test/confluence")
    assert fetcher.confluence.url == "https://example.test/confluence"
    assert fetcher._v2_adapter is None
    with patch.object(fetcher.confluence._session, "get") as get:
        get.return_value.json.return_value = {"space": {"key": "DOC"}}
        fetcher.ensure_content_allowed("1")
        assert get.call_args.args[0].endswith("/rest/api/content/1")

    backend = MagicMock()
    fetcher.confluence = backend
    page = {
        "id": "1",
        "title": "Title",
        "space": {"key": "DOC"},
        "body": {"storage": {"value": "Text"}},
        "version": {"number": 1},
    }
    backend.get_page_by_id.return_value = page
    backend.get_page_by_title.return_value = page
    backend.get_page_properties.return_value = []
    backend.create_page.return_value = page
    backend.get_page_comments.return_value = {"results": []}
    backend.add_comment.return_value = {"id": "2", "body": {"view": {"value": "Text"}}}
    backend.get_page_labels.return_value = {"results": []}
    backend.get_page_child_by_type.return_value = {"results": []}
    backend.get_attachments_from_content.return_value = {"results": []}
    backend.get_all_spaces.return_value = {"results": []}

    fetcher.get_page_content("1")
    fetcher.get_page_by_title("DOC", "Title")
    fetcher.create_page("DOC", "Title", "Text")
    fetcher.update_page("1", "Title", "Text")
    fetcher.get_page_history("1", 1)
    fetcher.get_page_children("1")
    fetcher.get_page_comments("1")
    fetcher.add_comment("1", "Text")
    fetcher.get_page_labels("1")
    fetcher.get_content_attachments("1")
    fetcher.get_spaces()
    fetcher.delete_page("1")

    assert any(
        c.kwargs.get("version") == 1 for c in backend.get_page_by_id.call_args_list
    )
    for name in (
        "get_page_by_title",
        "create_page",
        "update_page",
        "get_page_child_by_type",
        "get_page_comments",
        "add_comment",
        "get_page_labels",
        "get_attachments_from_content",
        "get_all_spaces",
        "remove_page",
    ):
        getattr(backend, name).assert_called()
    assert not backend._session.method_calls


def test_cloud_property_writes_use_the_property_id() -> None:
    fetcher = client("basic", SITE)
    session = fetcher.confluence._session
    prop = {"id": "42", "key": "content-appearance-published", "version": {"number": 4}}
    with (
        patch.object(session, "get") as get,
        patch.object(session, "put") as put,
        patch.object(session, "delete") as delete,
    ):
        get.return_value.json.return_value = {"results": [prop]}
        delete.return_value.status_code = 204
        assert fetcher._set_single_property("1", prop["key"], "full-width")
        assert fetcher._set_single_property("1", prop["key"], None)
        url = SITE + "/wiki/api/v2/pages/1/properties/42"
        put.assert_called_once_with(
            url,
            json={"key": prop["key"], "value": "full-width", "version": {"number": 5}},
        )
        delete.assert_called_once_with(url)


@pytest.mark.parametrize("status", [400, 401, 403, 429, 500])
def test_cloud_oauth_search_preserves_errors(status: int) -> None:
    fetcher = client("oauth", SITE)
    error = Response()
    error.status_code = status
    error.headers["Content-Type"] = "application/json" if status == 400 else "text/html"
    error._content = (
        b'{"message":"bad CQL"}' if status == 400 else b"<html>Error</html>"
    )
    expected = {
        400: RuntimeError,
        401: MCPAtlassianAuthenticationError,
        403: MCPAtlassianAuthenticationError,
    }.get(status, HTTPError)
    with (
        patch.object(
            fetcher.confluence._session, "request", return_value=error
        ) as send,
        pytest.raises(expected),
    ):
        fetcher.search("type=page")
    assert send.call_count == 1


@pytest.mark.parametrize("status", [200, 400])
def test_cloud_oauth_html_search_fallback(status: int) -> None:
    """The retry reaches content search through the gateway with the same CQL."""
    fetcher = client("oauth", SITE)
    html = Response()
    html.status_code = status
    html.headers["Content-Type"] = "text/html; charset=utf-8"
    html._content = b"<!DOCTYPE html><html>Bad Request</html>"
    content = Response()
    content.status_code = 200
    row = {"id": "7", "type": "page", "title": "Plan", "excerpt": "Notes📅"}
    content._content = json.dumps({"results": [row]}).encode()
    with patch.object(
        fetcher.confluence._session, "request", side_effect=[html, content]
    ) as send:
        (page,) = fetcher.search(r'siteSearch ~ "Team \"North\""', spaces_filter="QA")

    assert page.content.strip() == "Notes📅"
    assert page.model_dump_json().encode("utf-8")
    first, retry = [urlsplit(call.kwargs["url"]) for call in send.call_args_list]
    assert first.path == "/ex/confluence/test/rest/api/search"
    assert retry.path == "/ex/confluence/test/wiki/rest/api/content/search"
    expected = r'((siteSearch ~ "Team \"North\"") AND (space = DOC)) AND (space = QA)'
    assert parse_qs(first.query)["cql"] == parse_qs(retry.query)["cql"] == [expected]


def test_attachment_lookup_failure_never_retries_v1() -> None:
    fetcher = client("basic", SITE)
    with patch.object(
        fetcher.confluence._session, "get", side_effect=ValueError("lookup failed")
    ) as get:
        with pytest.raises(ValueError, match="lookup failed"):
            fetcher._find_attachments_by_filename(
                "1", "test.png", list_url="unused", headers={}
            )
        assert get.call_count == 1
        assert get.call_args.args[0].endswith("/api/v2/pages/1/attachments")


def test_child_summary_metadata(auth: Auth) -> None:
    """A sparse listing keeps its order while metadata follows its own cursor."""
    fetcher = client(auth, SITE)
    created = "2026-04-03T10:00:00Z"
    revised = "2026-04-05T15:00:00Z"
    listing = [
        {"id": "60", "title": "Skipped"},
        {"id": "61", "title": "Notes"},
        {"id": "62", "title": "Archive", "type": "folder"},
        {"id": "63", "title": "Outline"},
        {"id": "64", "title": "Unlisted"},
    ]
    detail = {
        "spaceId": "17",
        "createdAt": created,
        "version": {"number": 8, "createdAt": revised},
        "authorId": "writer",
    }
    replies = [
        {"results": listing},
        {"results": [dict(detail, id="63")], "_links": {"next": "?cursor=more"}},
        {"results": [dict(detail, id="61")]},
        {"key": "DOC", "name": "Documents", "id": "17"},
    ]
    with patch.object(fetcher.confluence._session, "get") as get:
        get.side_effect = [MagicMock(json=lambda data=data: data) for data in replies]
        children = fetcher.get_page_children("90", start=1, limit=4)

    assert [page.id for page in children] == ["61", "62", "63", "64"]
    assert children[1].type == "folder"
    assert children[3].title == "Unlisted"
    for page in (children[0], children[2]):
        assert page.url == f"{SITE}/wiki/spaces/DOC/pages/{page.id}"
        assert page.created == created and page.updated == revised
        assert page.to_simplified_dict()["author"] == "writer"
        assert not page.content
    assert get.call_count == 4
    for call in get.call_args_list[1:3]:
        assert call.args[0].endswith("/api/v2/pages")
        assert call.kwargs["params"]["id"] == ["61", "63", "64"]
        assert "body-format" not in call.kwargs["params"]
    assert get.call_args_list[2].kwargs["params"]["cursor"] == "more"


def test_partial_child_metadata_keeps_known_dates_and_version() -> None:
    """A detail response can add an edit date without a version number."""
    fetcher = client("basic", SITE)
    created = "2026-03-01T10:00:00Z"
    edited = "2026-03-03T11:00:00Z"
    child = {
        "id": "41",
        "title": "Notes",
        "history": {"createdDate": created},
        "version": {"number": 7},
    }
    detail = {"id": "41", "version": {"createdAt": edited}}
    with patch.object(fetcher.confluence._session, "get") as get:
        get.side_effect = [
            MagicMock(json=lambda: {"results": [child]}),
            MagicMock(json=lambda: {"results": [detail]}),
        ]
        (page,) = fetcher.get_page_children("40")

    assert page.created == created
    assert page.updated == edited
    assert page.version and page.version.number == 7
