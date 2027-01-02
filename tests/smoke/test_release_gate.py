"""Check publishing dependencies and run the main CI guard against local fixtures."""

import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[2] / ".github/workflows"


def _jobs(workflow: str) -> dict[str, Any]:
    path = WORKFLOWS / f"{workflow}.yml"
    return yaml.safe_load(path.read_text(encoding="utf-8"))["jobs"]


def test_publishers_require_the_same_gate() -> None:
    required = {"main-ci", "unit", "smoke", "wheel", "docker", "audit"}
    assert required <= _jobs("release-gate").keys()
    for workflow, job in (
        ("publish", "pypi-publish"),
        ("docker-publish", "build-and-push"),
    ):
        jobs = _jobs(workflow)
        gate = jobs["release-gate"]
        assert gate["uses"] == "./.github/workflows/release-gate.yml"
        assert gate["permissions"] == {"contents": "read", "actions": "read"}
        assert jobs[job]["needs"] == "release-gate"


def test_gate_uses_separate_runner_pools_for_python_313() -> None:
    strategy = _jobs("release-gate")["unit"]["strategy"]
    assert strategy["fail-fast"] is False
    assert {"macos-26-intel", "windows-latest"} <= {
        row["os"] for row in strategy["matrix"]["include"] if row["python"] == "3.13"
    }


@pytest.mark.skipif(sys.platform == "win32", reason="The main CI guard runs on Ubuntu")
@pytest.mark.parametrize("workflow", ["tests", "lint", "docs"])
@pytest.mark.parametrize(
    "latest",
    [
        "current completed success",
        "old completed success",
        "current in_progress",
        "current completed failure",
        "current completed cancelled",
        "",
    ],
)
def test_main_guard_accepts_only_current_success(workflow: str, latest: str) -> None:
    guard = _jobs("release-gate")["main-ci"]["steps"][0]["run"]
    fixture = r"""
    gh() {
      case "$2" in
        repos/fixture/repo/commits/main) echo current ;;
        repos/fixture/repo/actions/workflows/*.yml/runs\?branch=main\&event=push\&per_page=1)
          if [[ "$2" == *"/$WORKFLOW.yml/"* ]]; then
            echo "$LATEST"
          else
            echo "current completed success"
          fi ;;
        *) exit 2 ;;
      esac
    }
    """
    result = subprocess.run(
        ["bash", "-c", fixture + guard],
        env={
            "GITHUB_REPOSITORY": "fixture/repo",
            "WORKFLOW": workflow,
            "LATEST": latest,
        },
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == (0 if latest == "current completed success" else 1)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("exact", 0),
        ("new", 1),
        ("gone", 1),
        ("different", 1),
        ("fixed", 1),
        ("status", 1),
        ("error", 2),
    ],
)
def test_audit_requires_exact_reviewed_findings(monkeypatch, change, expected):
    import json

    from scripts import check_release_audit

    step = _jobs("release-gate")["audit"]["steps"][-1]
    assert step["run"] == "python3 scripts/check_release_audit.py"
    entries = step["env"]["REVIEWED_ADVISORIES"]
    monkeypatch.setenv("REVIEWED_ADVISORIES", entries)
    findings = []
    for line in entries.splitlines():
        package, advisory, fixes, comment = line.split(maxsplit=3)
        name, version = package.split("==")
        assert comment.startswith("# ") and comment[2:].strip()
        findings.append(
            {
                "dependency": {"name": name, "version": version},
                "display_id": advisory,
                "fix_versions": [] if fixes == "none" else fixes.split(","),
            }
        )
    assert len({f["display_id"] for f in findings}) == len(findings)
    if change == "new":
        findings.append(dict(findings[0], display_id="unexpected"))
    elif change == "gone":
        findings.pop()
    elif change == "different":
        findings[0]["display_id"] = "unexpected"
    elif change == "fixed":
        findings[0]["fix_versions"] = ["99.0"]
    statuses = ["quarantined"] if change == "status" else []
    report = {
        "summary": {
            "audited_packages": 128,
            "vulnerabilities": len(findings),
            "adverse_statuses": len(statuses),
        },
        "vulnerabilities": findings,
        "adverse_statuses": statuses,
    }

    def audit(args, **kwargs):
        assert args == [
            "uv",
            "audit",
            "--frozen",
            "--no-dev",
            "--output-format",
            "json",
        ]
        if change == "error":
            return subprocess.CompletedProcess(args, 2, b"")
        return subprocess.CompletedProcess(args, 1, json.dumps(report))

    monkeypatch.setattr(subprocess, "run", audit)
    assert check_release_audit.main() == expected
