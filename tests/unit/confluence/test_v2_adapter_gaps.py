"""Confluence Cloud attachment, move and historical page contracts."""

from json import JSONDecodeError
from unittest.mock import MagicMock

import pytest
from requests import Response, Session
from requests.exceptions import HTTPError, ReadTimeout

from src.mcp_atlassian.confluence.v2_adapter import ConfluenceV2Adapter

SITE = "https://example.atlassian.net/wiki"


@pytest.fixture
def session() -> MagicMock:
    return MagicMock(spec=Session)


@pytest.fixture
def adapter(session: MagicMock) -> ConfluenceV2Adapter:
    return ConfluenceV2Adapter(session=session, base_url=SITE)


@pytest.mark.parametrize(
    ("method", "verb"),
    [("get_attachment_by_id", "get"), ("delete_attachment", "delete")],
)
@pytest.mark.parametrize("status", [401, 403, 404, 503])
def test_attachment_http_errors(
    adapter: ConfluenceV2Adapter,
    session: MagicMock,
    method: str,
    verb: str,
    status: int,
) -> None:
    response = Response()
    response.status_code = status
    request = getattr(session, verb)
    request.return_value = response
    operation = getattr(adapter, method)

    if status in (401, 403):
        with pytest.raises(HTTPError, match=f"{status} Client Error") as caught:
            operation("att42")
        assert caught.value.response is response
    else:
        message = (
            "Attachment 'att42' not found"
            if status == 404
            else f"Failed to {verb} attachment 'att42': 503 Server Error"
        )
        with pytest.raises(ValueError, match=message) as error:
            operation("att42")
        assert isinstance(error.value.__cause__, HTTPError)
        assert error.value.__cause__.response is response

    request.assert_called_once_with(f"{SITE}/api/v2/attachments/att42")


def test_delete_timeout_is_reported_without_resending(
    adapter: ConfluenceV2Adapter, session: MagicMock
) -> None:
    timeout = ReadTimeout("response timed out")
    session.delete.side_effect = timeout
    with pytest.raises(
        ValueError, match="Failed to delete attachment 'att42': response timed out"
    ) as caught:
        adapter.delete_attachment("att42")
    assert caught.value.__cause__ is timeout
    session.delete.assert_called_once_with(f"{SITE}/api/v2/attachments/att42")


def test_attachment_invalid_json_identifies_the_file(
    adapter: ConfluenceV2Adapter, session: MagicMock
) -> None:
    malformed = JSONDecodeError("Expected JSON", "<html>", 0)
    session.get.return_value.json.side_effect = malformed
    with pytest.raises(
        ValueError, match="Failed to get attachment 'att42': Expected JSON"
    ) as caught:
        adapter.get_attachment_by_id("att42")
    assert caught.value.__cause__ is malformed


@pytest.mark.parametrize("space_id", ["2", None])
def test_move_requires_target_in_named_space(
    adapter: ConfluenceV2Adapter, session: MagicMock, space_id: str | None
) -> None:
    session.get.return_value.json.side_effect = [
        {"results": [{"key": "TEAM", "id": "1"}]},
        {"id": "33", "spaceId": space_id},
    ]
    with pytest.raises(ValueError, match="TEAM"):
        adapter.move_page("20", target_id="33", target_space_key="TEAM")
    session.put.assert_not_called()


def test_move_to_space_requires_homepage(
    adapter: ConfluenceV2Adapter, session: MagicMock
) -> None:
    session.get.return_value.json.return_value = {
        "results": [{"key": "TEAM", "id": "1"}]
    }
    with pytest.raises(ValueError, match="homepage"):
        adapter.move_page("20", target_space_key="TEAM")
    session.put.assert_not_called()


@pytest.mark.parametrize("position", ["above", "after"])
def test_move_to_space_refuses_positions_beside_homepage(
    adapter: ConfluenceV2Adapter, session: MagicMock, position: str
) -> None:
    session.get.return_value.json.return_value = {
        "results": [{"key": "TEAM", "id": "1", "homepageId": "33"}]
    }
    with pytest.raises(ValueError, match="target_parent_id"):
        adapter.move_page("20", position=position, target_space_key="TEAM")
    session.put.assert_not_called()


def test_move_requires_destination(
    adapter: ConfluenceV2Adapter, session: MagicMock
) -> None:
    with pytest.raises(ValueError, match="target"):
        adapter.move_page("20")
    session.get.assert_not_called()
    session.put.assert_not_called()


@pytest.mark.parametrize("status", [401, 403])
def test_move_preserves_auth_error(
    adapter: ConfluenceV2Adapter, session: MagicMock, status: int
) -> None:
    response = Response()
    response.status_code = status
    session.put.return_value = response
    with pytest.raises(HTTPError, match=f"{status} Client Error") as caught:
        adapter.move_page("20", position="above", target_id="33")
    assert caught.value.response is response
    session.put.assert_called_once_with(f"{SITE}/rest/api/content/20/move/before/33")


def test_move_server_error_names_page(
    adapter: ConfluenceV2Adapter, session: MagicMock
) -> None:
    response = Response()
    response.status_code = 502
    session.put.return_value = response
    with pytest.raises(ValueError, match="Failed to move page '20': 502 Server Error"):
        adapter.move_page("20", position="below", target_id="33")
    session.put.assert_called_once_with(f"{SITE}/rest/api/content/20/move/after/33")


@pytest.mark.parametrize(
    "failure", [HTTPError("upstream disconnected"), ReadTimeout("response timed out")]
)
def test_move_failure_names_page_and_original_error(
    adapter: ConfluenceV2Adapter, session: MagicMock, failure: Exception
) -> None:
    session.put.side_effect = failure
    with pytest.raises(ValueError, match=f"Failed to move page '20': {failure}") as err:
        adapter.move_page("20", target_id="33")
    assert err.value.__cause__ is failure
    session.put.assert_called_once()


@pytest.mark.parametrize(
    ("optional", "expected"),
    [
        ({}, {}),
        (
            {"createdAt": "2025-01-01T00:00:00Z", "message": "Edit", "authorId": "a1"},
            {
                "when": "2025-01-01T00:00:00Z",
                "message": "Edit",
                "by": {"accountId": "a1", "displayName": "a1"},
            },
        ),
    ],
)
def test_historical_page_preserves_flat_version_and_attachments(
    adapter: ConfluenceV2Adapter, session: MagicMock, optional: dict, expected: dict
) -> None:
    attachments = {"results": [{"id": "att42", "title": "draft.txt"}]}
    session.get.return_value.json.return_value = {
        "id": "20",
        "number": 3,
        "children": {"attachment": attachments},
        "body": {"storage": {"value": "<p>Draft</p>"}},
        **optional,
    }

    page = adapter.get_page_by_version("20", 3)

    session.get.assert_called_once_with(
        f"{SITE}/api/v2/pages/20", params={"version": 3, "body-format": "storage"}
    )
    assert page["version"] == {"number": 3, **expected}
    assert page["children"]["attachment"] == attachments
    assert page["body"]["storage"]["value"] == "<p>Draft</p>"
