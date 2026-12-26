"""Regression tests for the published source archive."""

import os
import subprocess
import tarfile
from pathlib import Path


def test_sdist_only_ships_package_and_metadata(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[2]
    subprocess.run(
        [os.environ.get("UV", "uv"), "build", "--sdist", "--out-dir", str(tmp_path)],
        cwd=root,
        check=True,
        timeout=120,
    )
    (archive,) = tmp_path.glob("*.tar.gz")
    with tarfile.open(archive) as tar:
        files = {member.name.split("/", 1)[1] for member in tar if member.isfile()}

    metadata = {"LICENSE", "README.md", "pyproject.toml", "PKG-INFO"}
    sources = {
        path.relative_to(root).as_posix()
        for path in (root / "src/mcp_atlassian").rglob("*.py")
    }
    assert metadata | sources <= files
    # Hatchling also bundles the VCS exclusion file for wheel builds.
    files.discard(".gitignore")
    outside_package = {
        path for path in files - metadata if not path.startswith("src/mcp_atlassian/")
    }
    assert not outside_package
