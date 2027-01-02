"""Render the Helm chart and check the defaults a plain install depends on."""

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).parents[2]
CHART = ROOT / "helm"
HELM = shutil.which("helm")

pytestmark = pytest.mark.skipif(HELM is None, reason="helm is not installed")


def _container(*set_args: str) -> dict[str, Any]:
    assert HELM is not None
    command = [HELM, "template", "t", str(CHART)]
    for arg in set_args:
        command += ["--set", arg]
    rendered = subprocess.run(
        command, check=True, capture_output=True, text=True
    ).stdout
    deployment = next(
        doc
        for doc in yaml.safe_load_all(rendered)
        if doc and doc.get("kind") == "Deployment"
    )
    container: dict[str, Any] = deployment["spec"]["template"]["spec"]["containers"][0]
    return container


def _env_names(container: dict[str, Any]) -> set[str]:
    return {entry["name"] for entry in container.get("env", [])}


def test_default_image_follows_chart_app_version() -> None:
    app_version = yaml.safe_load((CHART / "Chart.yaml").read_text(encoding="utf-8"))[
        "appVersion"
    ]
    image_tag = yaml.safe_load((CHART / "values.yaml").read_text(encoding="utf-8"))[
        "image"
    ]["tag"]

    assert image_tag == ""
    assert _container()["image"].endswith(f":{app_version}")


def test_stdio_keeps_stdin_open_and_logs_to_stderr() -> None:
    container = _container("transport=stdio", "config.loggingStdout=true")

    assert container.get("stdin") is True
    assert "MCP_LOGGING_STDOUT" not in _env_names(container)


def test_http_transport_honours_logging_stdout() -> None:
    container = _container("transport=streamable-http", "config.loggingStdout=true")

    assert "stdin" not in container
    assert "MCP_LOGGING_STDOUT" in _env_names(container)


def test_stdio_exec_command_passes_the_main_process_flags(tmp_path: Path) -> None:
    # NOTES.txt starts each stdio client with `kubectl exec ... mcp-atlassian`,
    # which inherits the container env but not its args. helm template does
    # not render NOTES, so render it through a ConfigMap in a copy of the chart.
    assert HELM is not None
    chart = tmp_path / "chart"
    shutil.copytree(CHART, chart)
    shutil.copy(chart / "templates" / "NOTES.txt", chart / "notes.txt")
    (chart / "templates" / "notes-test.yaml").write_text(
        "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: notes\ndata:\n"
        '  notes: {{ tpl (.Files.Get "notes.txt") . | toJson }}\n'
    )
    command = [HELM, "template", "t", str(chart), "--show-only"]
    command += ["templates/notes-test.yaml"]
    for arg in (
        "transport=stdio",
        "config.verbose=true",
        "config.enabledTools=jira_get_issue",
    ):
        command += ["--set", arg]
    rendered = subprocess.run(
        command, check=True, capture_output=True, text=True, encoding="utf-8"
    ).stdout
    notes = yaml.safe_load(rendered)["data"]["notes"]

    assert (
        '-c mcp-atlassian -- mcp-atlassian -v --enabled-tools "jira_get_issue"' in notes
    )
