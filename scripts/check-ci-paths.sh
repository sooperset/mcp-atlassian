#!/usr/bin/env bash
# From the repository root, exercise each workflow's PR gate using local commits.
set -euo pipefail

ruby -ryaml <<'RUBY'
  {"lint" => "lint", "docs" => "check", "tests" => "test"}.each do |workflow, name|
    config = YAML.safe_load(File.read(".github/workflows/#{workflow}.yml"))
    triggers = config["on"] || config[true]
    %w[push pull_request].each do |event|
      abort "#{workflow} trigger" unless triggers[event] == {"branches" => ["main"]}
    end
    job = config.fetch("jobs").fetch(name)
    abort "#{workflow} job" if job.key?("if") || job.key?("needs")
    if name == "test"
      abort unless job["name"] == "Run pytest on Python ${{ matrix.python-version }}"
      abort unless job.dig("strategy", "matrix", "python-version") == %w[3.10 3.11 3.12 3.13]
    end
    checkout, paths, *work = job.fetch("steps")
    abort unless checkout.dig("with", "fetch-depth") == 2
    abort unless paths["id"] == "paths" && paths["if"] == "github.event_name == 'pull_request'"
    abort unless paths.dig("env", "BASE") == "${{ github.event.pull_request.base.sha }}"
    abort unless paths["run"] == "bash scripts/ci-paths.sh #{workflow}"
    abort if work.empty?
    abort unless work.all? { |step| step["if"] == "steps.paths.outputs.docs_only != 'true'" }
  end
RUBY

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
git init -q -b fixture "$tmp/repo"
mkdir "$tmp/repo/scripts"
cp scripts/ci-paths.sh "$tmp/repo/scripts/"
cd "$tmp/repo"
git config user.name Fixture
git config user.email fixture@example.invalid
git config commit.gpgsign false
git add scripts/ci-paths.sh
git commit -qm base
export GITHUB_OUTPUT="$tmp/output"

check_change() {
  local expected=$1 file=$2 value=$3 workflow output
  BASE=$(git rev-parse HEAD)
  export BASE
  mkdir -p "$(dirname "$file")"
  printf '%s\n' "$value" > "$file"
  git add -A
  git commit -qm fixture
  for workflow in tests docs lint; do
    : > "$GITHUB_OUTPUT"
    if [[ $expected == invalid && $workflow == lint ]]; then
      if bash scripts/ci-paths.sh lint > "$tmp/error" 2>&1; then
        echo "Lint accepted invalid $file" >&2
        exit 1
      fi
      continue
    fi
    bash scripts/ci-paths.sh "$workflow"
    output=docs_only=true
    if [[ $expected == full || ($expected == generator && $workflow == docs) ]]; then
      output=
    fi
    if [[ $(< "$GITHUB_OUTPUT") != "$output" ]]; then
      echo "Unexpected $workflow decision for $file ($expected)" >&2
      exit 1
    fi
  done
}

check_change quick docs/installation.mdx 'Text 123'
check_change quick 'docs/guides/with spaces.md' 'Example'
check_change invalid docs/installation.mdx 'Trailing space '
check_change invalid .github/ISSUE_TEMPLATE/bug_report.yml 'name: ['
check_change quick .github/ISSUE_TEMPLATE/bug_report.yml 'name: Bug'
check_change quick .github/pull_request_template.md 'What changed?'
check_change quick .github/FUNDING.yml 'github: example'
check_change quick README.md 'Introduction'
check_change invalid docs.json '{"name":'
check_change quick docs.json '{"name":"Example"}'
check_change generator README.md '98 tools total'
check_change generator README.md 'No count'
check_change generator docs/configuration.mdx '3 core toolsets'
check_change generator docs/configuration.mdx 'TOOLSETS'
check_change generator docs/configuration.mdx '--toolsets'
check_change generator docs.json '{"description":"98 tools"}'
check_change generator docs/tools-reference.mdx 'Overview'
check_change generator docs/tools/jira.mdx 'Example'
check_change full docs/_overrides/jira.yaml 'example: test'
check_change full docs/templates/example.mdx 'Template'
check_change full scripts/templates/example.mdx.j2 'Template'
check_change full .github/workflows/test.yml 'name: Example'
check_change full .github/ISSUE_TEMPLATE/example.py 'pass'
check_change full pyproject.toml '[project]'
check_change full Dockerfile 'FROM scratch'
check_change full uv.lock 'version = 1'
check_change full sample.py 'pass'
git mv sample.py docs/moved.md
check_change full CONTRIBUTING.md 'Mixed change with a rename'
export BASE=missing
for workflow in tests docs lint; do
  : > "$GITHUB_OUTPUT"
  bash scripts/ci-paths.sh "$workflow" 2> "$tmp/error"
  [[ ! -s "$GITHUB_OUTPUT" ]]
done
echo 'Workflow triggers, job names, step guards and path decisions passed.'
