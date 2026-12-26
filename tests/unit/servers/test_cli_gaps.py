"""Command-line options at the boundary between Click and the running service."""

import os
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import AsyncMock, patch

import pytest
from click.testing import CliRunner

if TYPE_CHECKING:
    from src import mcp_atlassian
    from src.mcp_atlassian.servers import main_mcp
else:
    import mcp_atlassian
    from mcp_atlassian.servers import main_mcp


@pytest.fixture
def server() -> Iterator[AsyncMock]:
    with (
        patch.dict(os.environ, clear=True),
        patch.object(mcp_atlassian, "logger"),
        patch.object(mcp_atlassian, "setup_logging"),
        patch.object(mcp_atlassian, "setup_signal_handlers"),
        patch.object(mcp_atlassian, "ensure_clean_exit"),
        patch.object(main_mcp, "run_async", new_callable=AsyncMock) as run,
    ):
        yield run


def test_cli_overrides_file_for_http_and_service_config(
    server: AsyncMock, tmp_path: Path
) -> None:
    settings = tmp_path / "settings"
    settings.write_text("TRANSPORT=sse\nPORT=8123\nJIRA_PROJECTS_FILTER=OLD\n")
    args = [
        "--env-file",
        str(settings),
        "--transport",
        "streamable-http",
        "--stateless",
        "--host",
        "127.0.0.1",
        "--port",
        "8124",
        "--path",
        "/tools",
        "-vv",
        "--enabled-tools",
        "jira_search,confluence_get_page",
        "--toolsets",
        "all",
        "--read-only",
        "--jira-projects-filter",
        "APP,OPS",
        "--confluence-spaces-filter",
        "DOC",
        "--jira-url",
        "https://jira.example.org",
        "--confluence-url",
        "https://wiki.example.org",
        "--jira-ssl-verify",
        "--no-confluence-ssl-verify",
    ]
    result = CliRunner().invoke(mcp_atlassian.main, args)
    assert result.exit_code == 0, result.exception
    server.assert_awaited_once_with(
        transport="streamable-http",
        host="127.0.0.1",
        port=8124,
        path="/tools",
        log_level="debug",
        stateless_http=True,
    )
    expected = {
        "READ_ONLY_MODE": "true",
        "ENABLED_TOOLS": "jira_search,confluence_get_page",
        "TOOLSETS": "all",
        "JIRA_PROJECTS_FILTER": "APP,OPS",
        "CONFLUENCE_SPACES_FILTER": "DOC",
        "JIRA_URL": "https://jira.example.org",
        "CONFLUENCE_URL": "https://wiki.example.org",
        "JIRA_SSL_VERIFY": "true",
        "CONFLUENCE_SSL_VERIFY": "false",
    }
    assert {key: os.environ[key] for key in expected} == expected


@pytest.mark.parametrize(
    "options",
    [
        {
            "jira-username": "sam",
            "jira-token": "sample",
            "confluence-username": "lee",
            "confluence-token": "sample2",
        },
        {"jira-personal-token": "sample", "confluence-personal-token": "sample2"},
        {
            "oauth-client-id": "app",
            "oauth-client-secret": "sample",
            "oauth-redirect-uri": "https://client.example.org/oauth",
            "oauth-scope": "read:jira-work",
            "oauth-cloud-id": "site",
            "oauth-access-token": "sample2",
        },
    ],
)
def test_cli_supplies_service_auth_settings(
    server: AsyncMock, options: dict[str, str]
) -> None:
    args = ["--transport", "sse", "-v"]
    for key, value in options.items():
        args.extend([f"--{key}", value])
    with patch.object(mcp_atlassian, "load_dotenv"):
        result = CliRunner().invoke(mcp_atlassian.main, args)
    assert result.exit_code == 0, result.exception
    server.assert_awaited_once()
    assert server.await_args is not None
    assert server.await_args.kwargs["log_level"] == "info"
    for key, value in options.items():
        name = key.upper().replace("-", "_")
        if key.startswith("oauth-"):
            name = "ATLASSIAN_" + name
        elif key in ("jira-token", "confluence-token"):
            name = name.replace("_TOKEN", "_API_TOKEN")
        assert os.environ[name] == value


@pytest.mark.parametrize("exit_code", [0, 1])
def test_setup_exits_without_starting_server(server: AsyncMock, exit_code: int) -> None:
    with (
        patch.object(mcp_atlassian, "load_dotenv"),
        patch(
            "mcp_atlassian.utils.oauth_setup.run_oauth_setup", return_value=exit_code
        ) as setup,
    ):
        result = CliRunner().invoke(mcp_atlassian.main, ["--oauth-setup"])
    setup.assert_called_once_with()
    assert result.exit_code == exit_code
    server.assert_not_called()
