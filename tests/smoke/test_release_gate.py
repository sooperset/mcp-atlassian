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
    assert {"main-ci", "unit", "smoke", "docker", "audit"} <= _jobs(
        "release-gate"
    ).keys()
    for workflow, job in (
        ("publish", "pypi-publish"),
        ("docker-publish", "build-and-push"),
    ):
        jobs = _jobs(workflow)
        gate = jobs["release-gate"]
        assert gate["uses"] == "./.github/workflows/release-gate.yml"
        assert gate["permissions"] == {"contents": "read", "actions": "read"}
        assert jobs[job]["needs"] == "release-gate"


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
