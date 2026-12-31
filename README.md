# MCP Atlassian

[![PyPI Version](https://img.shields.io/pypi/v/mcp-atlassian)](https://pypi.org/project/mcp-atlassian/)
[![PyPI Downloads](https://img.shields.io/pypi/dm/mcp-atlassian)](https://pypistats.org/packages/mcp-atlassian)
[![Run Tests](https://github.com/sooperset/mcp-atlassian/actions/workflows/tests.yml/badge.svg)](https://github.com/sooperset/mcp-atlassian/actions/workflows/tests.yml)
[![License](https://img.shields.io/github/license/sooperset/mcp-atlassian)](LICENSE)

Let your AI assistant search, read and update **Jira** and **Confluence**. Works with Atlassian Cloud and with Server/Data Center, in any client that supports the [Model Context Protocol](https://modelcontextprotocol.io).

https://github.com/user-attachments/assets/d6b21933-48f3-4596-9447-94a36c853342

## Set up

Paste this into Claude Code, Codex, Cursor or another agent that can run commands on your computer:

```text
Set up mcp-atlassian for me by following https://mcp-atlassian.soomiles.com/docs/agent-setup.md
```

The agent installs the server, adds it to your client and checks the connection. You tell it your site address and paste an API token into a file on your computer. The token does not go into the chat.

<details>
<summary><b>Set up by hand</b></summary>

1. Install [uv](https://docs.astral.sh/uv/getting-started/installation/).
2. Create an [API token](https://id.atlassian.com/manage-profile/security/api-tokens).
3. Add this to your client's MCP configuration and restart the client:

```json
{
  "mcpServers": {
    "mcp-atlassian": {
      "command": "uvx",
      "args": ["mcp-atlassian"],
      "env": {
        "JIRA_URL": "https://your-company.atlassian.net",
        "JIRA_USERNAME": "your.email@company.com",
        "JIRA_API_TOKEN": "your_api_token",
        "CONFLUENCE_URL": "https://your-company.atlassian.net/wiki",
        "CONFLUENCE_USERNAME": "your.email@company.com",
        "CONFLUENCE_API_TOKEN": "your_api_token"
      }
    }
  }
}
```

For Server/Data Center, replace the username and API token with `JIRA_PERSONAL_TOKEN` and `CONFLUENCE_PERSONAL_TOKEN`.

[Installation](https://mcp-atlassian.soomiles.com/docs/installation) covers each client, Docker and pip. [Authentication](https://mcp-atlassian.soomiles.com/docs/authentication) covers OAuth 2.0.

</details>

## Try it

- "Which issues assigned to me are due this week?"
- "Read the meeting notes under this Confluence page and create a Jira story for each action item."
- "Move PROJ-123 to In Review and add a comment that says what changed."
- "Write a Confluence page that summarizes what we finished this sprint."

## What it can do

| | Jira | Confluence |
|---|---|---|
| **Find** | Search with JQL, boards, sprints, worklogs | Search with CQL, page trees, history |
| **Write** | Create, edit, link and transition issues | Create, edit and move pages |
| **Discuss** | Comments, watchers | Comments, inline comments, labels |
| **Files** | Upload and download attachments | Upload and download attachments |
| **Service desk** | Queues, requests, SLA metrics | |

**98 tools total**. See the [tools reference](https://mcp-atlassian.soomiles.com/docs/tools-reference).

## Control what the agent can do

| Setting | Effect |
|---|---|
| `READ_ONLY_MODE=true` | Turns off every tool that changes data |
| `TOOLSETS=default` | Loads only the core tools |
| `TOOL_LIST_PROFILE=compact` | Shows a short tool list first. The agent looks up the other tools when it needs them |
| `ENABLED_TOOLS=jira_search,jira_get_issue` | Loads only the tools you name |
| `JIRA_PROJECTS_FILTER=PROJ,OPS` | Limits Jira searches to these projects |
| `CONFLUENCE_SPACES_FILTER=DEV,TEAM` | Limits Confluence searches to these spaces |

The agent always has the permissions of the account that owns the token. See [Configuration](https://mcp-atlassian.soomiles.com/docs/configuration) for every setting.

## Supported versions

| | Cloud | Server/Data Center |
|---|---|---|
| **Jira** | Yes | 8.14 or later |
| **Confluence** | Yes | 6.0 or later |

## Documentation

- [Troubleshooting](https://mcp-atlassian.soomiles.com/docs/troubleshooting)
- [Run one server for a team over HTTP](https://mcp-atlassian.soomiles.com/docs/http-transport)
- [Common workflows](https://mcp-atlassian.soomiles.com/docs/guides/common-workflows)
- For language models: [`llms.txt`](https://mcp-atlassian.soomiles.com/llms.txt), [`llms-full.txt`](https://mcp-atlassian.soomiles.com/llms-full.txt)

## Sponsors

<p>
  <a href="https://neon.com"><picture><source media="(prefers-color-scheme: dark)" srcset="https://neon.com/badges/open-source/sponsored-by-neon-dark.svg"><img src="https://neon.com/badges/open-source/sponsored-by-neon-light.svg" alt="Sponsored by Neon" height="32"></picture></a>&nbsp;&nbsp;
  <a href="https://exa.ai/?utm_source=github&amp;utm_medium=readme&amp;utm_campaign=oss_builder_grant&amp;utm_content=oss_f984e3c16d1db2bb26e74af6815ac633"><picture><source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/sooperset/mcp-atlassian/main/docs/images/sponsors/exa-dark.svg"><img src="https://raw.githubusercontent.com/sooperset/mcp-atlassian/main/docs/images/sponsors/exa-light.svg" alt="Sponsored by Exa" height="32"></picture></a>
</p>

Sponsored by **Exa**, the search engine for AI. [Try Exa Search →](<https://exa.ai/?utm_source=github&utm_medium=readme&utm_campaign=oss_builder_grant&utm_content=oss_f984e3c16d1db2bb26e74af6815ac633>)

## Contributing

[CONTRIBUTING.md](CONTRIBUTING.md) explains the development setup, and [RELEASING.md](RELEASING.md) the release steps. Report security problems as described in [SECURITY.md](SECURITY.md).

## License

MIT. See [LICENSE](LICENSE). Not an official Atlassian product.
