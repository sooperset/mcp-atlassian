#!/usr/bin/env bash
# Called inside each PR job so every required check still reports a result.
set -euo pipefail

# Compare the checked-out merge to its base. Treat moves as deletion plus
# addition. Leave docs_only unset on unknown paths or comparison failures.
if ! git diff --quiet --no-renames "$BASE" HEAD -- . \
    ':(exclude,glob)*.md' ':(exclude)docs.json' ':(exclude)LICENSE' \
    ':(exclude,glob)docs/**/*.md' ':(exclude,glob)docs/**/*.mdx' \
    ':(exclude,glob)docs/**/*.png' ':(exclude,glob)docs/**/*.svg' \
    ':(exclude,glob).github/*.md' \
    ':(exclude,glob).github/ISSUE_TEMPLATE/*.md' \
    ':(exclude,glob).github/ISSUE_TEMPLATE/*.yml' \
    ':(exclude,glob).github/ISSUE_TEMPLATE/*.yaml' \
    ':(exclude,glob,icase).github/pull_request_template/*.md' \
    ':(exclude)CODEOWNERS' ':(exclude).github/CODEOWNERS' \
    ':(exclude).github/FUNDING.yml' ':(exclude).github/labeler.yaml' \
    ':(exclude).github/labeler.yml' ':(exclude).github/dependabot.yml' ||
   ! git diff --quiet --no-renames "$BASE" HEAD -- docs/_overrides docs/templates; then
  exit 0
fi

case "$1" in
  docs)
    # Keep generated pages and COUNT_RULES in generate_tool_docs.py covered.
    # A changed line containing any digit triggers the check, including deletions.
    if ! git diff --quiet --no-renames "$BASE" HEAD -- docs/tools docs/tools-reference.mdx ||
       ! git diff --quiet --no-renames --text -G'[0-9]' "$BASE" HEAD -- \
           README.md docs/configuration.mdx docs.json; then
      exit 0
    fi
    ;;
  lint)
    git diff --check "$BASE" HEAD
    ruby -rjson -ryaml -e '
      if File.file?("docs.json")
        config = JSON.parse(File.read("docs.json"))
        abort "docs.json must contain an object" unless config.is_a?(Hash)
      end
      Dir[".github/{ISSUE_TEMPLATE/*,FUNDING,dependabot,labeler}.{yml,yaml}"].each do |path|
        YAML.parse_file(path)
      end
    '
    ;;
  tests) ;;
  *) exit 0 ;;
esac

echo "docs_only=true" >> "$GITHUB_OUTPUT"
