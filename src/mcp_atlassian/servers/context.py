from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from mcp_atlassian.confluence.config import ConfluenceConfig
    from mcp_atlassian.jira.config import JiraConfig


@dataclass(frozen=True)
class MainAppContext:
    """
    Context holding fully configured Jira and Confluence configurations
    loaded from environment variables at server startup.
    These configurations include any global/default authentication details.
    """

    full_jira_config: JiraConfig | None = None
    full_confluence_config: ConfluenceConfig | None = None
    has_deferred_jira_auth: bool = False
    has_deferred_confluence_auth: bool = False
    read_only: bool = False
    enabled_tools: list[str] | None = None
    enabled_toolsets: set[str] | None = None
    compact_tool_list: bool = False
