import inspect
import logging
from unittest.mock import MagicMock

import pytest
from fastmcp.exceptions import ToolError
from fastmcp.tools import tool
from fastmcp.tools.function_tool import ToolMeta
from requests.exceptions import HTTPError

from mcp_atlassian.exceptions import MCPAtlassianAuthenticationError
from mcp_atlassian.utils.decorators import (
    check_write_access,
    deprecated_tool,
    format_http_error,
    handle_atlassian_api_errors,
    handle_auth_errors,
    handle_tool_errors,
)
from mcp_atlassian.utils.http import ResponseTooLargeError


class DummyContext:
    def __init__(self, read_only):
        self.request_context = MagicMock()
        self.request_context.lifespan_context = {
            "app_lifespan_context": MagicMock(read_only=read_only)
        }


@pytest.mark.asyncio
async def test_check_write_access_blocks_in_read_only():
    @check_write_access
    async def dummy_tool(ctx, x):
        return x * 2

    ctx = DummyContext(read_only=True)
    with pytest.raises(ToolError) as exc:
        await dummy_tool(ctx, 3)
    assert "read-only mode" in str(exc.value)


@pytest.mark.asyncio
async def test_check_write_access_allows_in_writable():
    @check_write_access
    async def dummy_tool(ctx, x):
        return x * 2

    ctx = DummyContext(read_only=False)
    result = await dummy_tool(ctx, 4)
    assert result == 8


@pytest.mark.asyncio
async def test_handle_tool_errors_wraps_exception_as_tool_error():
    @handle_tool_errors
    async def failing_tool():
        raise ValueError("something went wrong")

    with pytest.raises(ToolError) as exc:
        await failing_tool()
    assert "Error calling tool 'failing_tool'" in str(exc.value)
    assert "something went wrong" in str(exc.value)


@pytest.mark.asyncio
async def test_handle_tool_errors_passes_through_tool_error():
    @handle_tool_errors
    async def tool_with_tool_error():
        raise ToolError("explicit tool error")

    with pytest.raises(ToolError) as exc:
        await tool_with_tool_error()
    assert "explicit tool error" in str(exc.value)


@pytest.mark.asyncio
async def test_handle_tool_errors_preserves_return_value():
    @handle_tool_errors
    async def good_tool():
        return "success"

    result = await good_tool()
    assert result == "success"


# --- deprecated_tool tests ---


def _tool_metadata(func) -> ToolMeta:
    metadata = getattr(func, "__fastmcp__", None)
    assert isinstance(metadata, ToolMeta)
    return metadata


def test_deprecated_tool_prefixes_existing_description():
    @deprecated_tool("jira_discover")
    @tool(description="Find Jira fields.")
    async def legacy_description_tool():
        return None

    metadata = _tool_metadata(legacy_description_tool)
    assert metadata.description == ("DEPRECATED: use jira_discover. Find Jira fields.")


@pytest.mark.asyncio
async def test_deprecated_tool_warns_once(caplog):
    @deprecated_tool("jira_discover")
    @tool()
    async def legacy_warning_tool():
        return None

    with caplog.at_level(logging.WARNING):
        for _ in range(3):
            await legacy_warning_tool()

    warnings = [
        record
        for record in caplog.records
        if record.levelno == logging.WARNING
        and "legacy_warning_tool" in record.getMessage()
    ]
    assert len(warnings) == 1


def test_deprecated_tool_replaces_toolset_tag_with_legacy():
    @deprecated_tool("jira_discover")
    @tool(tags={"jira", "read", "toolset:jira_fields"})
    async def legacy_tagged_tool():
        return None

    metadata = _tool_metadata(legacy_tagged_tool)
    assert metadata.tags == {"jira", "read", "toolset:legacy"}


@pytest.mark.asyncio
async def test_deprecated_tool_preserves_arguments_and_return_value():
    @deprecated_tool("jira_discover")
    @tool()
    async def legacy_behavior_tool(value: int, *, multiplier: int = 1) -> int:
        return value * multiplier

    assert str(inspect.signature(legacy_behavior_tool)) == (
        "(value: int, *, multiplier: int = 1) -> int"
    )
    assert await legacy_behavior_tool(4, multiplier=3) == 12


# --- handle_auth_errors tests ---


def _make_http_error(status_code: int) -> HTTPError:
    """Create an HTTPError with a mocked response."""
    response = MagicMock()
    response.status_code = status_code
    err = HTTPError(response=response)
    return err


class _FakeService:
    """Dummy class to test the self-bound decorator."""

    @handle_auth_errors("Test API")
    def do_work(self, value: str) -> str:
        return f"ok:{value}"

    @handle_auth_errors("Test API")
    def raise_http_error(self, status_code: int) -> None:
        raise _make_http_error(status_code)

    @handle_auth_errors("Test API")
    def raise_value_error(self) -> None:
        raise ValueError("bad input")


def test_handle_auth_errors_returns_value():
    svc = _FakeService()
    assert svc.do_work("hello") == "ok:hello"


@pytest.mark.parametrize("status_code", [401, 403])
def test_handle_auth_errors_catches_auth_errors(
    status_code: int,
) -> None:
    svc = _FakeService()
    with pytest.raises(MCPAtlassianAuthenticationError) as exc:
        svc.raise_http_error(status_code)
    assert "Authentication failed" in str(exc.value)
    assert str(status_code) in str(exc.value)


def test_handle_auth_errors_passes_through_404():
    svc = _FakeService()
    with pytest.raises(HTTPError) as exc:
        svc.raise_http_error(404)
    assert exc.value.response.status_code == 404


def test_handle_auth_errors_passes_through_non_http_error():
    svc = _FakeService()
    with pytest.raises(ValueError, match="bad input"):
        svc.raise_value_error()


def test_handle_auth_errors_passes_through_no_response():
    """HTTPError with response=None should re-raise."""

    class Svc:
        @handle_auth_errors("Test API")
        def fail(self) -> None:
            raise HTTPError(response=None)

    with pytest.raises(HTTPError):
        Svc().fail()


def test_api_errors_name_a_too_large_response_instead_of_a_network_error():
    class Service:
        @handle_atlassian_api_errors("Jira API")
        def search(self) -> None:
            raise ResponseTooLargeError("Response body passed the 10 byte limit")

    with pytest.raises(ValueError) as exc:
        Service().search()
    assert str(exc.value) == (
        "Jira API response to search is too large: "
        "Response body passed the 10 byte limit"
    )


# --- format_http_error & Jira field error preservation tests ---


def _make_json_http_error(
    message: str,
    payload: object,
    status_code: int = 400,
) -> HTTPError:
    """Create an HTTPError whose response.json() returns ``payload``."""
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload
    return HTTPError(message, response=response)


def test_format_http_error_preserves_single_field_key():
    err = _make_json_http_error(
        "This field is required",
        {
            "errorMessages": [],
            "errors": {"customfield_12345": "This field is required"},
        },
    )
    assert format_http_error(err) == "customfield_12345: This field is required"


def test_format_http_error_preserves_error_messages_and_multiple_fields():
    err = _make_json_http_error(
        "Issue create failed\nThis field is required\nSummary is required",
        {
            "errorMessages": ["Issue create failed"],
            "errors": {
                "customfield_12345": "This field is required",
                "summary": "Summary is required",
            },
        },
    )
    assert format_http_error(err) == (
        "Issue create failed; customfield_12345: This field is required; "
        "summary: Summary is required"
    )


def test_format_http_error_falls_back_when_response_is_none():
    err = HTTPError("Bad Request", response=None)
    assert format_http_error(err) == "Bad Request"


def test_format_http_error_falls_back_when_response_is_non_json():
    response = MagicMock()
    response.status_code = 502
    response.json.side_effect = ValueError("No JSON")
    err = HTTPError("502 Bad Gateway", response=response)
    assert format_http_error(err) == "502 Bad Gateway"


@pytest.mark.parametrize(
    "payload",
    [
        {"errorMessages": ["Issue Does Not Exist"], "errors": {}},
        {"errors": ["not a dict"]},
        ["not", "a", "dict"],
    ],
)
def test_format_http_error_falls_back_when_errors_dict_absent_or_empty(payload):
    err = _make_json_http_error("Original message", payload)
    assert format_http_error(err) == "Original message"


@pytest.mark.asyncio
async def test_handle_tool_errors_preserves_jira_field_keys_from_http_error():
    @handle_tool_errors
    async def jira_create_issue():
        raise _make_json_http_error(
            "This field is required",
            {
                "errorMessages": [],
                "errors": {"customfield_12345": "This field is required"},
            },
        )

    with pytest.raises(ToolError) as exc:
        await jira_create_issue()
    assert str(exc.value) == (
        "Error calling tool 'jira_create_issue': "
        "customfield_12345: This field is required"
    )


@pytest.mark.asyncio
async def test_handle_tool_errors_enriches_wrapped_http_error_cause():
    @handle_tool_errors
    async def jira_update_issue():
        http_err = _make_json_http_error(
            "This field is required",
            {
                "errorMessages": [],
                "errors": {"customfield_12345": "This field is required"},
            },
        )
        raise ValueError(f"Failed to update issue PROJ-1: {http_err}") from http_err

    with pytest.raises(ToolError) as exc:
        await jira_update_issue()
    assert str(exc.value) == (
        "Error calling tool 'jira_update_issue': "
        "Failed to update issue PROJ-1: customfield_12345: This field is required"
    )


def test_handle_atlassian_api_errors_preserves_jira_field_keys():
    class Service:
        @handle_atlassian_api_errors("Jira API")
        def create(self) -> None:
            raise _make_json_http_error(
                "This field is required",
                {
                    "errorMessages": [],
                    "errors": {"customfield_12345": "This field is required"},
                },
            )

    with pytest.raises(HTTPError) as exc:
        Service().create()
    assert str(exc.value) == "customfield_12345: This field is required"
    assert exc.value.response is not None
    assert exc.value.response.status_code == 400


def test_handle_atlassian_api_errors_reraises_original_when_no_field_errors():
    original = HTTPError("Not Found", response=None)

    class Service:
        @handle_atlassian_api_errors("Jira API")
        def fetch(self) -> None:
            raise original

    with pytest.raises(HTTPError) as exc:
        Service().fetch()
    assert exc.value is original
