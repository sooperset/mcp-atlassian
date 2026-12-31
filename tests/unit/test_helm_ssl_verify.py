"""Render the Helm chart and check how sslVerify reaches the container."""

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

SERVICES = {"jira": "JIRA_SSL_VERIFY", "confluence": "CONFLUENCE_SSL_VERIFY"}


def _env(tmp_path: Path, values: dict[str, Any]) -> dict[str, Any]:
    """Render the chart with a values file and return the container env."""
    assert HELM is not None
    values_file = tmp_path / "values.yaml"
    values_file.write_text(yaml.safe_dump(values), encoding="utf-8")
    rendered = subprocess.run(
        [HELM, "template", "t", str(CHART), "-f", str(values_file)],
        check=True,
        capture_output=True,
        text=True,
        encoding="utf-8",
    ).stdout
    deployment = next(
        doc
        for doc in yaml.safe_load_all(rendered)
        if doc and doc.get("kind") == "Deployment"
    )
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    return {entry["name"]: entry.get("value") for entry in container["env"]}


@pytest.mark.parametrize("service", list(SERVICES))
@pytest.mark.parametrize(
    ("ssl_verify", "expected"),
    [
        pytest.param(False, "false", id="yaml-false"),
        pytest.param(0, "0", id="yaml-zero"),
        pytest.param("false", "false", id="string-false"),
        pytest.param("no", "no", id="string-no"),
        pytest.param(True, "true", id="yaml-true"),
        pytest.param("true", "true", id="string-true"),
    ],
)
def test_ssl_verify_value_reaches_the_container(
    tmp_path: Path, service: str, ssl_verify: object, expected: str
) -> None:
    """A false sslVerify must not be dropped, or SSL stays verified."""
    env = _env(tmp_path, {service: {"sslVerify": ssl_verify}})

    assert env.get(SERVICES[service]) == expected


@pytest.mark.parametrize("service", list(SERVICES))
@pytest.mark.parametrize(
    "ssl_verify",
    [pytest.param(None, id="null"), pytest.param("", id="empty")],
)
def test_unset_ssl_verify_leaves_the_app_default(
    tmp_path: Path, service: str, ssl_verify: object
) -> None:
    """An unset or empty sslVerify sets no variable, so the app default applies."""
    env = _env(tmp_path, {service: {"sslVerify": ssl_verify}})

    assert SERVICES[service] not in env
