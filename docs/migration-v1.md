---
title: "Upgrade to v0.25"
description: "Check Jira writes, field values, error handling and server settings before upgrading."
---

## Breaking changes in v0.25.0

Check scripts that depend on the behaviors below before upgrading to
[v0.25.0](https://github.com/sooperset/mcp-atlassian/releases/tag/v0.25.0)
or later. You can keep your existing tool names and required arguments.

### Jira writes

- In `jira_add_worklog`, Jira converts `1d` and `1w` using the site's time
  tracking settings. On a site with eight-hour days, `1d` records eight
  hours. Use `3600` or `3600s` for exactly one hour. Invalid durations can now
  fail instead of recording one minute.
- Run `jira_batch_create_issues` with `validate_only` set to `true` first.
  A missing required value, unresolved assignee or subtask without
  a parent stops the batch before submission. Jira can still reject individual
  rows after submission. Check which issues exist before retrying.
- Inspect `operations_performed` and `operations_failed` after
  `jira_update_issue`. An unknown field or invalid parent can block the field
  update while another operation, such as adding a comment, succeeds.
  The server checks `status` in `fields` for a matching transition before
  saving any fields. A separate `transition` argument takes precedence and
  runs after the field update.

### Cascading selects

- Accept a string for a parent alone and an object for a parent with
  a selected child. The field's `value` can now be
  `{"value":"Region","child":{"value":"West"}}`. Either option can also
  include an `id`.
- When listing available choices, read `child_options` under each parent in
  `jira_get_field_options` on both Cloud and Server/Data Center. With
  `values_only` set to `true`, parents with children use `value` and
  `children`. Other choices are strings.

### Errors and deployment

- Handle tool errors for failed `jira_search_fields` lookups, refused
  Confluence attachment deletions and HTTP 401 or 403 errors on Confluence
  comments, child pages and page deletion. Earlier versions could report an
  empty result or success in these cases.
- If `Retry-After` exceeds `ATLASSIAN_RETRY_MAX_RETRY_AFTER`
  (60 seconds by default), the server returns the response immediately.
  Wait for the requested delay before retrying.
- Configure at least one service before starting stdio. With
  neither service configured, the process exits with an error. HTTP clients
  can still supply credentials per request.
- Remove any unused `SOCKS_PROXY`, `JIRA_SOCKS_PROXY` or
  `CONFLUENCE_SOCKS_PROXY` settings. They now route requests when there is
  no proxy for the specific URL scheme.

## What changed in v0.25.1

[Version 0.25.1](https://github.com/sooperset/mcp-atlassian/releases/tag/v0.25.1)
adds [agent setup](/docs/agent-setup) and a [sign-in check](/docs/installation)
with `--check`. To shorten the initial tool list, opt in to
[compact mode](/docs/tools-reference#compact-tool-list). Existing setups
keep the full list of permitted tools.

## What changed in v0.25.2

Update to [version 0.25.2](https://github.com/sooperset/mcp-atlassian/releases/tag/v0.25.2)
to use these changes.

- Route scoped API tokens through the gateway with
  [a Cloud ID](/docs/authentication).
- To remove a Jira comment, use `jira_edit_comment` with `action` set to
  `delete`. Omit `body` and `visibility`. To remove Jira attachments, pass
  their IDs in `delete_attachments` to `jira_update_issue`. Review the IDs
  before approving a write. If you already allow these two tools, that
  permission now covers deleting.
- Jira Cloud converts Markdown images to links. Confluence keeps list
  items indented by two spaces under their parent.

## Enable legacy tools during migration

No tools have moved to `legacy` yet. Setting `TOOLSETS=legacy` alone leaves
the list empty. Use `TOOLSETS=default,legacy` to include the six core groups,
or `TOOLSETS=all` for all groups. `ENABLED_TOOLS` still limits either selection.

When deprecating a tool as part of [the v1 migration](https://github.com/sooperset/mcp-atlassian/issues/1104),
add its replacement to this table. See the
[contribution guide](https://github.com/sooperset/mcp-atlassian/blob/main/CONTRIBUTING.md#community-tool-proposals).

| Old tool | New outcome tool |
| --- | --- |
