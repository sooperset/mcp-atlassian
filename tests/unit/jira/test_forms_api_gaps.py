"""Form attachments at the Forms REST request boundary."""

from typing import Literal
from unittest.mock import ANY, MagicMock, patch

import pytest
from requests import Response, Session
from requests.exceptions import HTTPError, ReadTimeout

from src.mcp_atlassian.exceptions import MCPAtlassianAuthenticationError
from src.mcp_atlassian.jira import JiraConfig, JiraFetcher
from src.mcp_atlassian.utils.oauth import BYOAccessTokenOAuthConfig

FORM = "1946b8b7-8f03-4dc0-ac2d-5fac0d960c6a"
FORM_PATH = f"/issue/TEAM-1/form/{FORM}"


@pytest.fixture
def forms(mock_config: JiraConfig, mock_atlassian_jira: MagicMock) -> JiraFetcher:
    mock_config.auth_type = "oauth"
    mock_config.oauth_config = BYOAccessTokenOAuthConfig("sample", cloud_id="site")
    with patch("src.mcp_atlassian.jira.client.Jira", return_value=mock_atlassian_jira):
        return JiraFetcher(config=mock_config)


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"attachments": [{"id": "42"}]}, [{"id": "42"}]),
        ({"attachments": "not a list"}, []),
        ({}, []),
    ],
)
def test_form_attachment_metadata(
    mock_atlassian_jira: MagicMock, forms: JiraFetcher, payload: dict, expected: list
) -> None:
    request = mock_atlassian_jira.session.request
    request.return_value.json.return_value = payload
    assert forms.get_form_attachments("TEAM-1", FORM.upper()) == expected
    assert request.call_args.kwargs["url"].endswith(f"{FORM_PATH}/attachment")
    request.assert_called_once_with(
        method="GET",
        url=ANY,
        json=None,
        timeout=30,
        headers={"Accept": "application/json", "Content-Type": "application/json"},
    )


@pytest.mark.parametrize("status", [403, 404, 503])
def test_form_attachment_errors(
    mock_atlassian_jira: MagicMock, forms: JiraFetcher, status: int
) -> None:
    response = Response()
    response.status_code = status
    response.url = f"https://api.atlassian.com{FORM_PATH}/attachment"
    response._content = b"upstream error"
    mock_atlassian_jira.session.request.return_value = response
    if status == 404:
        assert forms.get_form_attachments("TEAM-1", FORM) == []
        return
    if status == 403:
        with pytest.raises(
            MCPAtlassianAuthenticationError,
            match="Insufficient permissions for Forms API request",
        ):
            forms.get_form_attachments("TEAM-1", FORM)
    else:
        with pytest.raises(Exception, match="HTTP error Forms API request: 503") as exc:
            forms.get_form_attachments("TEAM-1", FORM)
        assert isinstance(exc.value.__cause__, HTTPError)


@pytest.mark.parametrize("auth_type", ["pat", "oauth"])
def test_form_timeout_preserves_network_error(
    mock_atlassian_jira: MagicMock,
    forms: JiraFetcher,
    auth_type: Literal["oauth", "pat"],
) -> None:
    forms.config.auth_type = auth_type
    forms.config.personal_token = "sample"
    timeout = ReadTimeout("Form service timed out")
    with patch.object(Session, "request") as send:
        request = mock_atlassian_jira.session.request if auth_type == "oauth" else send
        request.side_effect = timeout
        with pytest.raises(ReadTimeout, match="Form service timed out") as exc:
            forms.get_form_attachments("TEAM-1", FORM)
        assert exc.value is timeout
        request.assert_called_once()
        if auth_type == "pat":
            assert (
                request.call_args.kwargs["headers"]["Authorization"] == "Bearer sample"
            )


def test_empty_delete_response_requires_no_decoding(
    mock_atlassian_jira: MagicMock, forms: JiraFetcher
) -> None:
    request = mock_atlassian_jira.session.request
    request.return_value.content = b""
    forms.delete_form("TEAM-1", FORM)
    request.assert_called_once()
    assert request.call_args.kwargs["method"] == "DELETE"
    assert request.call_args.kwargs["url"].endswith(FORM_PATH)
    request.return_value.json.assert_not_called()


def test_missing_oauth_session_rejects_delete(
    mock_atlassian_jira: MagicMock, forms: JiraFetcher
) -> None:
    mock_atlassian_jira.session = None
    with pytest.raises(ValueError, match="OAuth session not available"):
        forms.delete_form("TEAM-1", FORM)
