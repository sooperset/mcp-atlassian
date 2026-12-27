"""Regression coverage for the settings reference check."""

from pathlib import Path

import click
import pytest

from scripts import check_config_docs as checker


def test_source_names() -> None:
    source = """
LIMIT_ENV = "MAX_RESULTS"
get_int_env(LIMIT_ENV, 1)
os.environ["OUTPUT"] = "not an input"
flag = os.environ["FLAG"]
url = os.environ.get(f"{prefix}_URL")
for key in (f"{service.upper()}_CLOUD_ID", "ATLASSIAN_CLOUD_ID"):
    os.getenv(key)
"""
    assert checker.source_names(source) == {
        "MAX_RESULTS",
        "FLAG",
        "JIRA_URL",
        "CONFLUENCE_URL",
        "JIRA_CLOUD_ID",
        "CONFLUENCE_CLOUD_ID",
        "ATLASSIAN_CLOUD_ID",
    }


def test_compare_both_directions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(checker, "DEPENDENCY_SETTINGS", set())

    @click.command()
    @click.option("--verify/--no-verify")
    def cli(verify: bool) -> None:
        pass

    monkeypatch.setattr(checker, "main", cli)
    package = tmp_path / "src" / "mcp_atlassian"
    package.mkdir(parents=True)
    (package / "config.py").write_text('os.getenv("HOST")', encoding="utf-8")
    guide = tmp_path / "docs" / "configuration.mdx"
    guide.parent.mkdir()
    example = tmp_path / ".env.example"
    example.write_text("#HOST=localhost\n", encoding="utf-8")
    guide.write_text(
        "| `HOST` | `--verify`, `--no-verify`, `--help` |", encoding="utf-8"
    )
    assert checker.check()

    example.write_text("#OLD_HOST=localhost\n", encoding="utf-8")
    guide.write_text("| `OLD_HOST` | `--verify`, `--old`, `--help` |", encoding="utf-8")
    assert not checker.check()
    output = capsys.readouterr().out
    assert output.count("missing ['HOST'], stale ['OLD_HOST']") == 2
    assert "missing ['--no-verify'], stale ['--old']" in output
