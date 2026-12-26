"""Regression checks for the release smoke runner, without a package build."""

from __future__ import annotations

import io
import subprocess
import tarfile
import zipfile
from pathlib import Path

import pytest

from scripts import smoke_release as smoke


@pytest.mark.parametrize(
    "name",
    [
        "tests/unit/test_api.py",
        "pkg/test_read.py",
        "pkg/read_test.py",
        "pkg/.env",
        "pkg/.env.production",
        "config/credentials.json",
        "secrets.local.toml",
        "pkg/conftest.py",
        "private.KEY",
        "../outside",
    ],
)
def test_forbidden_files(name: str) -> None:
    assert smoke._forbidden(name)


def test_build_only_inherits_cache_and_offline_preferences(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("UV_OFFLINE", "1")
    monkeypatch.setenv("UV_INDEX_URL", "https://private.example.invalid")
    monkeypatch.setenv("JIRA_API_TOKEN", "must-not-be-inherited")
    monkeypatch.setenv("PYTHONPATH", "/source")

    def cache_dir(args: list[str], *, env: dict[str, str], **kwargs: object) -> str:
        assert args[0] == "calling-uv"
        assert args[-2:] == ["cache", "dir"]
        assert not {"JIRA_API_TOKEN", "UV_INDEX_URL", "PYTHONPATH"} & env.keys()
        return f"{tmp_path / 'cache'}\n"

    monkeypatch.setattr(subprocess, "check_output", cache_dir)
    env = smoke._build_environment(tmp_path, "calling-uv")
    assert env["HOME"] == str(tmp_path)
    assert env["UV_CACHE_DIR"] == str(tmp_path / "cache")
    assert env["UV_OFFLINE"] == "1"
    assert not {"JIRA_API_TOKEN", "UV_INDEX_URL", "PYTHONPATH"} & env.keys()


@pytest.mark.parametrize("broken", [False, True])
def test_inspects_both_archives(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, broken: bool
) -> None:
    monkeypatch.setattr(smoke, "ROOT", tmp_path)
    monkeypatch.setenv("GITHUB_REF_TYPE", "tag")
    monkeypatch.setenv("GITHUB_REF_NAME", "v1.0.1" if broken else "v1.0.0")
    config = b"""[project]
requires-python = ">=3.10"
classifiers = ["Programming Language :: Python :: 3"]
[project.scripts]
mcp-atlassian = "mcp_atlassian:main"
"""
    (tmp_path / "pyproject.toml").write_bytes(config)
    module = "mcp_atlassian/__init__.py"
    source = tmp_path / "src" / module
    source.parent.mkdir(parents=True)
    source.touch()
    metadata = b"""Name: mcp-atlassian
Version: 1.0.0
Requires-Python: >=3.10
Classifier: Programming Language :: Python :: 3
"""
    prefix = "mcp_atlassian-1.0.0"
    wheel = tmp_path / f"{prefix}-py3-none-any.whl"
    with zipfile.ZipFile(wheel, "w") as whl:
        dist = f"{prefix}.dist-info"
        for file in ("WHEEL", "RECORD", "licenses/LICENSE"):
            whl.writestr(f"{dist}/{file}", "")
        whl.writestr(f"{dist}/METADATA", metadata)
        target = "wrong" if broken else "main"
        whl.writestr(
            f"{dist}/entry_points.txt",
            f"[console_scripts]\nmcp-atlassian = mcp_atlassian:{target}\n",
        )
        whl.writestr(".env" if broken else module, "")
    sdist = tmp_path / f"{prefix}.tar.gz"
    with tarfile.open(sdist, "w:gz") as tar:
        for name, data in {
            "PKG-INFO": metadata.split(b"Classifier")[0] if broken else metadata,
            "pyproject.toml": config,
            "LICENSE": b"",
            "README.md": b"",
            f"src/{module}": b"",
            **({"tests/test_leak.py": b""} if broken else {}),
        }.items():
            member = tarfile.TarInfo(f"{prefix}/{name}")
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))

    checks = smoke.Checks()
    assert smoke._artifacts(wheel, sdist, checks) == "1.0.0"
    # Bad entry point, missing module, .env, classifier, tests and tag.
    assert checks.failed == (6 if broken else 0)


@pytest.mark.parametrize(
    ("code", "message", "failures"),
    [(0, "Missing JIRA_URL", 1), (1, "Traceback", 1), (1, "Missing JIRA_URL", 0)],
)
def test_missing_config_needs_error_and_exit_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    message: str,
    failures: int,
) -> None:
    monkeypatch.setenv("JIRA_API_TOKEN", "must-not-be-inherited")

    def run(
        args: list[str], *, env: dict[str, str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        assert "JIRA_API_TOKEN" not in env
        assert "PYTHONPATH" not in env
        if len(args) == 1:
            return subprocess.CompletedProcess(args, code, "", message)
        return subprocess.CompletedProcess(args, 0, "--transport version 1.0.0", "")

    monkeypatch.setattr(subprocess, "run", run)
    checks = smoke.Checks()
    smoke._cli(tmp_path / "mcp-atlassian", tmp_path, "1.0.0", checks)
    assert checks.failed == failures
