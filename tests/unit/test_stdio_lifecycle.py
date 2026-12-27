import json
import os
import subprocess
from pathlib import Path


def _build_probe_payload() -> str:
    messages = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "homebrew-probe", "version": "1.0"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
    ]
    return "\n".join(json.dumps(message) for message in messages) + "\n"


def test_stdio_homebrew_probe_exits_after_stdin_close() -> None:
    env = os.environ.copy()
    env.update(
        {
            "FASTMCP_CHECK_FOR_UPDATES": "off",
            "JIRA_URL": "https://example.atlassian.net",
            "JIRA_USERNAME": "user@example.com",
            "JIRA_API_TOKEN": "x",
        }
    )

    result = subprocess.run(
        ["uv", "run", "--frozen", "mcp-atlassian"],
        input=_build_probe_payload(),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
        timeout=15,
    )

    combined_output = f"{result.stdout}\n{result.stderr}"
    jsonrpc_lines = [
        line for line in combined_output.splitlines() if line.startswith('{"jsonrpc"')
    ]

    assert result.returncode == 0, combined_output[:1000]
    assert any('"id":1' in line for line in jsonrpc_lines), combined_output[:1000]
    # As of mcp-sdk 1.27, in-flight handlers are cancelled when the transport
    # closes. Since stdin reaches EOF immediately after the last message, the
    # tools/list response may be cancelled before reaching stdout. A clean exit
    # and initialize response are sufficient to verify shutdown behavior.


def test_stdio_without_service_configuration_fails_on_stderr(tmp_path: Path) -> None:
    """An unconfigured local client should see setup guidance before any RPC."""
    env = {
        key: os.environ[key]
        for key in ("PATH", "SYSTEMROOT", "WINDIR")
        if key in os.environ
    }
    env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        PYTHON_DOTENV_DISABLED="1",
        FASTMCP_CHECK_FOR_UPDATES="off",
        FASTMCP_SHOW_SERVER_BANNER="false",
    )
    result = subprocess.run(
        ["mcp-atlassian", "--transport", "stdio"],
        cwd=tmp_path,
        env=env,
        input="",
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 1
    assert not result.stdout
    assert "JIRA_URL" in result.stderr
    assert "CONFLUENCE_URL" in result.stderr
    assert "Traceback" not in result.stderr
