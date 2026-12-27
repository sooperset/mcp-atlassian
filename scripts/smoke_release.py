"""Build the release and exercise its installed console script against local fakes."""

from __future__ import annotations

import configparser
import json
import os
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import zipfile
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from email.parser import BytesParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urlsplit

import anyio
import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.sse import sse_client
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client
from packaging.utils import parse_sdist_filename, parse_wheel_filename
from packaging.version import Version

if sys.version_info >= (3, 11):
    import tomllib
else:
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
HOST = "127.0.0.1"
ENTRY = {"mcp-atlassian": "mcp_atlassian:main"}


class Checks:
    """Collect independent failures so a packaging issue cannot hide a CLI defect."""

    def __init__(self) -> None:
        self.passed = 0
        self.failed = 0

    def check(self, ok: bool, name: str, detail: str = "") -> None:  # noqa: FBT001
        """Record one named release requirement."""
        if ok:
            self.passed += 1
            print(f"PASS {name}", flush=True)
        else:
            self.failed += 1
            print(f"FAIL {name} {detail}", file=sys.stderr, flush=True)


def _forbidden(name: str) -> bool:
    path = PurePosixPath(name.lower().replace("\\", "/"))
    return (
        path.is_absolute()
        or any(
            part in {"..", "test", "tests", "fixtures", ".git", ".ssh"}
            for part in path.parts
        )
        or path.name.startswith(("test_", ".env", "id_rsa", "id_ed25519"))
        or path.name.endswith(("_test.py", ".env", ".key", ".pem", ".p12", ".pfx"))
        or path.name in {".netrc", ".pypirc", ".npmrc", "conftest.py"}
        or path.name.split(".")[0] in {"secret", "secrets", "credentials", "token"}
    )


def _artifacts(wheel: Path, sdist: Path, checks: Checks) -> str:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]
    package = "mcp_atlassian"
    sources = {
        p.relative_to(ROOT / "src").as_posix()
        for p in (ROOT / "src" / package).rglob("*.py")
    }
    _, version, _, _ = parse_wheel_filename(wheel.name)
    dist = f"{package}-{version}.dist-info"
    prefix = f"{package}-{version}/"
    with zipfile.ZipFile(wheel) as whl, tarfile.open(sdist) as tar:
        wheel_files = set(whl.namelist())
        source_files = {m.name.removeprefix(prefix) for m in tar if not m.isdir()}
        info = tar.extractfile(prefix + "PKG-INFO")
        config = tar.extractfile(prefix + "pyproject.toml")
        if not info or not config:
            raise ValueError("Missing sdist metadata")
        source_project = tomllib.loads(config.read().decode())["project"]
        entries = configparser.ConfigParser()
        entries.read_string(whl.read(f"{dist}/entry_points.txt").decode())
        checks.check(
            dict(entries["console_scripts"])
            == source_project["scripts"]
            == project["scripts"]
            == ENTRY,
            "console entry points",
        )
        checks.check(
            sources | {f"{dist}/RECORD", f"{dist}/WHEEL", f"{dist}/licenses/LICENSE"}
            <= wheel_files,
            "wheel contents",
        )
        checks.check(
            {"README.md", "LICENSE", "pyproject.toml"} | {f"src/{p}" for p in sources}
            <= source_files,
            "sdist contents",
        )
        for kind, files, raw in (
            ("wheel", wheel_files, whl.read(f"{dist}/METADATA")),
            ("sdist", source_files, info.read()),
        ):
            metadata = BytesParser().parsebytes(raw, headersonly=True)
            checks.check(
                metadata["Name"] == "mcp-atlassian"
                and metadata["Version"] == str(version)
                and metadata["Requires-Python"] == project["requires-python"],
                f"{kind} name, version and Python requirement",
            )
            checks.check(
                sorted(metadata.get_all("Classifier", []))
                == sorted(project.get("classifiers", [])),
                f"{kind} classifiers match pyproject.toml",
            )
            bad = sorted(f for f in files if _forbidden(f))
            checks.check(
                not bad,
                f"{kind} excludes tests and secrets",
                f"({len(bad)} files, first three: {bad[:3]})",
            )
    checks.check(
        parse_sdist_filename(sdist.name) == ("mcp-atlassian", version)
        and version != Version("0.0.0"),
        f"distribution version {version}",
    )
    if os.getenv("GITHUB_REF_TYPE") == "tag":
        tag = os.environ["GITHUB_REF_NAME"]
        checks.check(version == Version(tag), f"version matches {tag}")
    return str(version)


def _build_environment(work: Path, uv_executable: str) -> dict[str, str]:
    """Keep uv's cache and offline preference without forwarding operator secrets."""
    paths = (
        "HOME",
        "USERPROFILE",
        "LOCALAPPDATA",
        "XDG_CACHE_HOME",
        "UV_CACHE_DIR",
        "SYSTEMROOT",
        "WINDIR",
        "PATH",
    )
    cache = subprocess.check_output(  # noqa: S603
        [uv_executable, "--no-config", "cache", "dir"],
        env={key: os.environ[key] for key in paths if key in os.environ},
        text=True,
        timeout=15,
    ).strip()
    return {
        **_environment(work),
        "PATH": os.environ.get("PATH", os.defpath),
        "UV_CACHE_DIR": cache,
        "UV_OFFLINE": os.environ.get("UV_OFFLINE", "false"),
        "UV_KEYRING_PROVIDER": "disabled",
    }


def _install(work: Path, checks: Checks) -> tuple[Path, str]:
    # uv run sets UV to its own executable. The project's uv may use an
    # incompatible cache format, which matters for an offline build.
    uv_executable = os.environ.get("UV", "uv")
    build_env = _build_environment(work, uv_executable)

    def uv(*args: str, **env: str) -> None:
        subprocess.run(  # noqa: S603
            [uv_executable, *args],
            cwd=ROOT,
            env={**build_env, **env},
            check=True,
            timeout=300,
        )

    uv("build", "--python", sys.executable, "--out-dir", str(work))
    (wheel,) = work.glob("*.whl")
    (sdist,) = work.glob("*.tar.gz")
    version = _artifacts(wheel, sdist, checks)
    venv = work / "runtime"
    uv(
        "sync",
        "--python",
        sys.executable,
        "--frozen",
        "--no-dev",
        "--quiet",
        "--no-install-project",
        UV_PROJECT_ENVIRONMENT=str(venv),
    )
    scripts = venv / ("Scripts" if os.name == "nt" else "bin")
    python = str(scripts / ("python.exe" if os.name == "nt" else "python"))
    uv("pip", "install", "--python", python, "--offline", "--no-deps", str(wheel))
    uv("pip", "check", "--python", python)
    exe = "mcp-atlassian.exe" if os.name == "nt" else "mcp-atlassian"
    return scripts / exe, version


def _environment(work: Path) -> dict[str, str]:
    # Never inherit operator credentials, .env settings or the source PYTHONPATH.
    return {
        "HOME": str(work),
        "USERPROFILE": str(work),
        "PATH": os.defpath,
        "PYTHONNOUSERSITE": "1",
        "PYTHON_DOTENV_DISABLED": "1",
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
        "FASTMCP_CHECK_FOR_UPDATES": "off",
        "FASTMCP_SHOW_SERVER_BANNER": "false",
        "MCP_ATLASSIAN_FILES_DIR": str(work / "files"),
        "TOOLSETS": "all",
        **{k: os.environ[k] for k in ("SYSTEMROOT", "WINDIR") if k in os.environ},
    }


def _cli(exe: Path, work: Path, version: str, checks: Checks) -> None:
    def run(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            [exe, *args],
            cwd=work,
            env=_environment(work),
            input="",
            capture_output=True,
            text=True,
            timeout=45,
        )

    help_text = run("--help")
    checks.check(
        help_text.returncode == 0 and "--transport" in help_text.stdout, "CLI --help"
    )
    reported = run("--version")
    checks.check(
        reported.returncode == 0
        and reported.stdout.strip().endswith(f"version {version}"),
        "CLI --version",
        reported.stdout,
    )
    empty = run()
    checks.check(
        empty.returncode > 0
        and any(
            word in empty.stderr.lower()
            for word in (
                "jira_url",
                "confluence_url",
                "not configured",
                "missing configuration",
            )
        ),
        "missing service configuration produces an actionable error",
        f"(exit {empty.returncode})",
    )


@contextmanager
def _fake(deployment: str) -> Iterator[tuple[dict[str, str], list[str]]]:
    """Serve just the configured REST calls as a loopback-only HTTP proxy."""
    cloud = deployment == "cloud"
    site = "http://release-smoke.atlassian.net" if cloud else "http://dc.invalid"
    labels = "/wiki/rest/api/content/42/label"
    read_labels = "/wiki/api/v2/pages/42/labels" if cloud else labels
    comment = f"/rest/api/{3 if cloud else 2}/issue/REL-1/comment"
    writes: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            pass

        def respond(self, data: object) -> None:
            body = json.dumps(data).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if path == "/rest/api/2/project/REL/versions":
                self.respond([{"id": "1", "name": f"{deployment}-version"}])
            elif path == read_labels:
                name = "shipped" if labels in writes else f"{deployment}-label"
                self.respond(
                    {"results": [{"id": "2", "name": name, "prefix": "global"}]}
                )
            else:
                self.send_error(404, f"Unexpected GET {path}")

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            writes.append(path)
            data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if path == labels and data.get("name") == "shipped":
                self.respond({"results": [data]})
            elif path == comment and isinstance(
                data.get("body"), dict if cloud else str
            ):
                self.respond(
                    {
                        "id": "99",
                        "body": data["body"],
                        "created": "2026-01-01T00:00:00.000+0000",
                        "author": {
                            "displayName": "Release Bot",
                            "accountId" if cloud else "name": "release",
                        },
                    }
                )
            else:
                self.send_error(400, f"Unexpected POST {path}")

    with ThreadingHTTPServer((HOST, 0), Handler) as server:
        proxy = f"http://{HOST}:{server.server_port}"
        env = {
            "JIRA_URL": site,
            "CONFLUENCE_URL": site + "/wiki",
            "ALLOW_GLOBAL_CRED_FALLBACK": "true",
            "MCP_ALLOWED_URL_DOMAINS": urlsplit(site).hostname or "",
            "HTTP_PROXY": proxy,
            "HTTPS_PROXY": proxy,
        }
        for service in ("JIRA", "CONFLUENCE"):
            if cloud:
                env[f"{service}_USERNAME"] = "smoke@example.invalid"
                env[f"{service}_API_TOKEN"] = "fixture"
            else:
                env[f"{service}_PERSONAL_TOKEN"] = "fixture"
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield env, writes
        finally:
            server.shutdown()
            thread.join()


@asynccontextmanager
async def _session(
    exe: Path, work: Path, env: dict[str, str], transport: str
) -> AsyncIterator[ClientSession]:
    if transport == "stdio":
        params = StdioServerParameters(command=str(exe), cwd=work, env=env)
        async with stdio_client(params) as streams, ClientSession(*streams) as session:
            yield session
        return

    with socket.socket() as sock:
        sock.bind((HOST, 0))
        port = sock.getsockname()[1]
    url = f"http://{HOST}:{port}"
    process = subprocess.Popen(  # noqa: S603
        [exe, "--transport", transport, "--host", HOST, "--port", str(port)],
        env=env,
        cwd=work,
        stdin=subprocess.DEVNULL,
    )
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            while process.poll() is None:
                try:
                    health = await client.get(f"{url}/healthz")
                    health.raise_for_status()
                    break
                except httpx.ConnectError:
                    await anyio.sleep(0.1)
            else:
                raise RuntimeError("MCP process exited before /healthz was ready")
        connect = (
            sse_client(f"{url}/sse")
            if transport == "sse"
            # The dedicated server exits below. Let its GET stream close first.
            else streamable_http_client(f"{url}/mcp", terminate_on_close=False)
        )
        async with (
            connect as channels,
            ClientSession(channels[0], channels[1]) as session,
        ):
            yield session
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


async def _probe(
    exe: Path,
    work: Path,
    checks: Checks,
    deployment: str,
    transport: str,
    **settings: str,
) -> None:
    reads = {
        "jira_get_project_versions": ({"project_key": "REL"}, f"{deployment}-version"),
        "confluence_get_labels": ({"page_id": "42"}, f"{deployment}-label"),
    }
    writes = {
        "jira_add_comment": (
            {"issue_key": "REL-1", "body": "release note"},
            "release note",
        ),
        "confluence_add_label": ({"page_id": "42", "name": "shipped"}, "shipped"),
    }
    label = " ".join([deployment, transport, *settings])
    print(f"Starting {label}", flush=True)
    with _fake(deployment) as (services, posted), anyio.fail_after(60):
        env = _environment(work) | services | settings
        async with _session(exe, work, env, transport) as client:
            await client.initialize()
            names = {t.name for t in (await client.list_tools()).tools}
            expected = reads.keys() | writes.keys()
            if "ENABLED_TOOLS" in settings:
                expected = {settings["ENABLED_TOOLS"]}
                visible = names == expected
            elif "READ_ONLY_MODE" in settings:
                expected = set(reads)
                visible = expected <= names and not names.intersection(writes)
            else:
                visible = expected <= names
            checks.check(visible, f"{label} list tools", f"missing {expected - names}")
            for name, (args, marker) in (reads | writes).items():
                before = len(posted)
                result = await client.call_tool(name, args)
                text = "".join(
                    item.text for item in result.content if item.type == "text"
                )
                if name in expected:
                    ok = (
                        not result.isError
                        and marker in text
                        and len(posted) == before + int(name in writes)
                    )
                else:
                    ok = (
                        result.isError
                        and "Unknown tool" in text
                        and len(posted) == before
                    )
                checks.check(ok, f"{label} {name}", text[:300])


async def _main() -> int:
    checks = Checks()
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = HOST
    scratch = ROOT / ".uv"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=scratch) as tmp:
        work = Path(tmp)
        (work / "files").mkdir()
        (work / ".env").touch()
        exe, version = _install(work, checks)
        _cli(exe, work, version, checks)
        for deployment in ("cloud", "dc"):
            for transport in ("stdio", "streamable-http", "sse"):
                await _probe(exe, work, checks, deployment, transport)
        await _probe(exe, work, checks, "dc", "stdio", READ_ONLY_MODE="true")
        await _probe(
            exe,
            work,
            checks,
            "cloud",
            "stdio",
            ENABLED_TOOLS="jira_get_project_versions",
        )
    print(f"Release smoke: {checks.passed} passed, {checks.failed} failed")
    return int(checks.failed > 0)


if __name__ == "__main__":
    raise SystemExit(anyio.run(_main))
