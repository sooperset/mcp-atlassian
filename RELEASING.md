# Releasing MCP Atlassian

Choose a version using the [release policy](CONTRIBUTING.md#release-process).
Prepare release notes for the exact commit you plan to tag. For a minor
release, open the notes with **Breaking changes**.

## Verify and publish

1. Wait for **Run Tests**, **Lint**, and **Docs** to pass on the current
   `main` commit.
2. Select **Actions > Release gate > Run workflow** and choose the candidate
   branch. Pushes to `release/**` and `release-*` branches start the same
   checks automatically. **Release gate** only verifies the build. Running
   either publisher manually can upload a release.
3. Once the checks pass, tag the verified commit, for example `v0.24.4`.
   Pushing a `v*.*.*` tag starts **Docker Publish**, which calls the
   [release gate](.github/workflows/release-gate.yml) on that tag before
   pushing to GHCR. Other tag pushes run the gate directly.
4. Verify the versioned image in GHCR. Publish the GitHub Release for the
   same tag. **Publish MCP-Atlassian to PyPI** runs the gate again before
   uploading. Check the version, wheel and source distribution on PyPI.

The gate uses a read-only GitHub token. Each publisher rebuilds from its
checked commit using its own publishing permissions. Pull requests to
`main` retain the Docker build without a registry login, upload or gate run.

## What the gate checks

- `main-ci` checks the latest push run of each of the three workflows on
  `main`. Each must have completed successfully on the current `main` commit.
  A missing, pending or stale run blocks publishing.
- `unit` runs the unit suite and smoke runner tests on Linux with Python
  3.10 through 3.13 and on macOS Intel and Windows with 3.13. The first run
  [could not acquire an arm64 runner](https://github.com/sooperset/mcp-atlassian/actions/runs/51923791712/job/160537019794).
  A queued job with no steps needs runner capacity. Keep the Linux
  versions aligned with [Run Tests](.github/workflows/tests.yml).
- `smoke` builds the wheel and source distribution. It checks metadata,
  classifiers, entry points, versions, expected source files and forbidden
  filenames. On tags it also compares the package version with the tag.
  It installs the wheel with locked runtime dependencies in a fresh environment.
- `wheel` installs the wheel without the lockfile or development dependencies.
  It uses FastMCP to check that the installed command advertises only
  `jira_get_issue` when that tool is selected. No Jira instance is needed.
- `docker` builds a local image with a test version, checks that the entry
  point reports it and verifies read-only tool discovery over stdio with
  container networking disabled.
- `audit` runs `uv audit --frozen --no-dev` on the locked runtime dependencies.

### Review the runtime audit

Run `uv audit --frozen --no-dev --output-format json` with the workflow's uv
version. The universal lock covers every supported Python and optional WPAD.
The raw command exits with status 1 while findings remain. The gate compares
the complete report with `REVIEWED_ADVISORIES` in the workflow. Each line
records the exact package version, displayed advisory ID, known fixes and
reason. A new or missing row, changed version or fix, adverse status or failed
audit blocks publishing.

Review both sides of a mismatch. Upgrade the affected package when possible
and remove obsolete rows in the same change. Before adding an exception,
trace the runtime path with `uv tree --frozen --no-dev --universal --invert
--package NAME`, check supported Python versions and document the reason
and review date. Revisit these assumptions when changing dependencies.

- Pydantic calls email-validator with deliverability checks disabled.
- PyPAC passes `cache_dir=None` to tldextract. Its disk cache returns before
  acquiring a filelock. The Python 3.10 dev resolver also requires filelock
  below 4 through virtualenv, even though dev packages are excluded at audit.
- The server uses md2conf for conversion. The orjson findings have no known
  fixes. Check again before using md2conf's publishing API.
- HTML conversion does not accept CSS selectors from callers.

## Reproduce a smoke failure

Run these commands from a checkout with release tags available.

```sh
uv sync --frozen --all-extras --dev
uv run --frozen pytest tests/smoke -q
uv run --frozen python scripts/smoke_release.py
```

Building and installing can download dependencies. With a populated uv
cache, set `UV_OFFLINE=1` to run from the cache. The service checks use
fixture credentials and a local HTTP server. No Atlassian account is needed.

The script checks `mcp-atlassian --help`, `--version` and an unconfigured
stdio launch. The last must explain how to configure a service and exit
nonzero. It exercises Jira project versions and comments and Confluence
labels for Cloud and Server/Data Center over stdio, Streamable HTTP and SSE.
It also checks that read-only mode and tool filters reject direct calls to
hidden tools. The script stops its servers and removes its temporary files.

## Recover from a failed gate

A failed or cancelled gate blocks that publisher. Inspect the first failing
job and any named `FAIL` lines. If a `main` run is pending, wait for it to
finish and rerun the failed jobs. For an audit finding, review the advisory
and update the lock through a pull request. Fix build or server failures on
a branch and verify the new commit. Use a fresh version if the old commit
was already tagged. Check both registries before retrying a partial release.
