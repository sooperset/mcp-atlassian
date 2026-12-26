# Contributing to MCP Atlassian

## What a pull request needs to merge

Open a pull request against `main` from a separate branch. Explain the change,
why it matters and how you verified it. Flag any breaking change. Link the
issue if there is one and address feedback if the maintainer requests changes.

The maintainer uses **squash merge only**. The PR must have no conflicts and
these five checks must pass.

- `lint`
- `check`
- `Run pytest on Python 3.10`
- `Run pytest on Python 3.11`
- `Run pytest on Python 3.12`

No approving review or review request is required. Your branch can be behind
`main`. **Rebase only to resolve a conflict.** Passing checks let the maintainer
merge. They do not trigger an automatic merge.

Use concise commit messages. Credit a reporter with `Reported-by:<name>`
and reference a related issue with `Github-Issue:#<number>` when applicable.

### Community tool proposals

During [#1104](https://github.com/sooperset/mcp-atlassian/issues/1104), we
defer community PRs that add tools until the relevant module is restructured.
Open a feature request describing the task and the result you need before
writing a new tool. If you already have a PR, leave the example there. There
is no need to keep rebasing it. Send fixes to existing behavior separately
so they can merge now. Documentation and tests are welcome throughout.

## What runs when

The table describes workflows that use `scripts/ci-paths.sh`. Branches
without this script run all steps on every pull request.

| Change | Required checks |
| --- | --- |
| Prose or repository metadata only | All five jobs report results. They compare the PR merge commit to its base. Lint checks whitespace, documentation JSON and metadata YAML. No Python setup or pytest run is needed. |
| Generated tool pages, or changed lines containing digits in `README.md`, `docs/configuration.mdx` or `docs.json` | The `check` job also runs the tool documentation generator in check mode. |
| Code, tests, workflows, dependencies, build files, templates for generated pages, overrides or any unrecognized path | Full pre-commit, generated documentation check and default pytest suite. Mixed changes take this path too. |
| Push to `main` | Full lint, documentation and test runs, even after a prose change. |

The quick path covers Markdown at the root, prose and images under `docs/`
(Markdown, MDX, PNG and SVG), `docs.json`, the license, issue and PR forms
and selected GitHub metadata. If the comparison fails, all checks run in
full. A new revision cancels the previous PR run.

Python 3.13 follows the same test policy but is advisory. Secret scanning,
the zizmor workflow audit and the Docker build also run on PRs. They are
outside the five required checks. Investigate any findings. PRs never publish.

## Working locally

For a prose edit, check the diff with `git diff --check`. To preview the
site, run `npx mint dev` with Node.js from the repository root and open
[localhost:3000](http://localhost:3000). The preview is optional.

For code, fork the repository if you need a writable copy. Clone it, then
create a branch. Use Python 3.10 or later and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/YOUR-USERNAME/mcp-atlassian.git
cd mcp-atlassian
git switch -c fix/issue-description
uv sync --frozen --all-extras --dev
```

The VS Code dev container is optional. To track the original repository from
a fork, use `git remote add upstream https://github.com/sooperset/mcp-atlassian.git`.
Run `uv run pre-commit install` once if you want hooks on staged files.
Copy `.env.example` to `.env` only if you need local service configuration.
Never commit credentials or post unredacted logs. Follow
[SECURITY.md](SECURITY.md) to report vulnerabilities privately.

### Checks for your change

Add a regression test for a fix and tests for new behavior. Mirror the source
layout under `tests/unit/` and reuse [test fixtures](tests/README.md). Run
the affected tests and hooks on the files you changed. This example checks
a change to one preprocessing test file.

```sh
uv run --frozen pytest tests/unit/preprocessing/test_preprocessing.py
uv run --frozen pre-commit run --files tests/unit/preprocessing/test_preprocessing.py
```

Use `uv run --frozen pytest` and `uv run --frozen pre-commit run --all-files`
to reproduce the full default checks locally. Integration tests are opt-in
with `uv run --frozen pytest tests/integration/ --integration`. Use mocks by
default. See [integration testing](tests/integration/README.md) before using
live services. State what you ran and any gaps in the PR.

Ruff handles formatting and import order. Target 88 columns, use absolute
imports, `snake_case` functions and `PascalCase` classes. Type functions with
modern Python syntax such as `type[T]`, `str | None` and `list[str]`. Write
Google-style docstrings for public APIs and catch specific exceptions.
The [hook configuration](.pre-commit-config.yaml) sets the mypy options.

### Tool documentation

After changing tool signatures, registrations, templates or overrides, run
`uv run python scripts/generate_tool_docs.py` and commit the generated diff.
Update category mappings and documented counts when needed. Verify with
`uv run python scripts/generate_tool_docs.py --check`. When deprecating a
tool, add its replacement to the [migration table](docs/migration-v1.md).

## Release process

The maintainer uses `0.MINOR.PATCH`. Compatible features and fixes normally
ship weekly as patches. Security fixes ship promptly on the latest minor.
Bump the minor for breaking changes, including renamed tools or fields,
changed defaults, or a dropped Python version. Start those release notes
with **Breaking changes**.

The maintainer verifies the exact candidate separately from PR checks.
Run the **Release gate** workflow when available. On branches without
that workflow, perform the checks below before publishing. A manual run
of either publisher can upload artifacts.

1. Confirm the latest Run Tests, Lint and Docs push runs passed on the current
   `main` commit. This includes Python 3.13.
2. Run the unit suite and smoke runner tests on Linux with Python 3.10
   through 3.13 and on macOS and Windows with Python 3.13.
3. Check the wheel and source archive, install the wheel and exercise the CLI
   and MCP over stdio, Streamable HTTP and SSE with local Cloud and Server/DC
   fakes. Verify read-only mode and tool filtering.
4. Build the container and verify its entry point and read-only tool discovery
   offline. Audit locked runtime dependencies with `uv audit --frozen --no-dev`.
5. Stop on failure or cancellation. Once verified, tag the candidate, check
   the versioned GHCR image, publish the GitHub Release for that tag and
   verify the wheel and source archive on PyPI.
