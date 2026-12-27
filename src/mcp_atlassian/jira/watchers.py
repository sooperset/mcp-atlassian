"""Module for Jira watcher operations."""

import logging
from typing import Any

from ..models.jira.common import JiraUser
from ..utils.urls import path_segment
from .client import JiraClient

logger = logging.getLogger("mcp-jira")


class WatchersMixin(JiraClient):
    """Mixin for Jira issue watcher operations."""

    def get_issue_watchers(self, issue_key: str) -> dict[str, Any]:
        """Get watchers for a specific issue.

        Args:
            issue_key: The issue key (e.g. 'PROJ-123').

        Returns:
            Dictionary with watcher count, is_watching flag,
            and list of watchers.
        """
        result = self.jira.issue_get_watchers(path_segment(issue_key))

        if not isinstance(result, dict):
            logger.error(
                "Unexpected response type from issue_get_watchers: %s",
                type(result),
            )
            return {
                "issue_key": issue_key,
                "watcher_count": 0,
                "is_watching": False,
                "watchers": [],
            }

        watchers = []
        for watcher_data in result.get("watchers", []):
            user = JiraUser.from_api_response(watcher_data)
            watchers.append(user.to_simplified_dict())

        return {
            "issue_key": issue_key,
            "watcher_count": result.get("watchCount", len(watchers)),
            "is_watching": result.get("isWatching", False),
            "watchers": watchers,
        }

    def _cloud_watcher_id(self, identifier: str) -> str:
        """Only subscribe a single exact match, never a partial search hit."""
        value = identifier.strip()
        by_name = value.startswith("name=")
        if by_name:
            value = value.removeprefix("name=").strip()
        if not value:
            raise ValueError("A watcher account ID, email or name is required.")

        # Account IDs may contain colons and can look like single-word names.
        email = not by_name and "@" in value
        if not by_name and not email and not any(char.isspace() for char in value):
            return value

        users = self.jira.user_find_by_user_string(query=value, start=0, limit=50)
        matches: set[str] = set()
        # A full page may hide another user with the same display name.
        if isinstance(users, list) and len(users) < 50:
            field = "emailAddress" if email else "displayName"
            for user in users:
                if not isinstance(user, dict):
                    continue
                label = user.get(field)
                account = user.get("accountId")
                if isinstance(label, str) and label.casefold() == value.casefold():
                    if not isinstance(account, str) or not account.strip():
                        raise ValueError("Matching watcher has no account ID.")
                    matches.add(account.strip())
        if len(matches) != 1:
            raise ValueError("Cannot identify one watcher. Supply an account ID.")
        return matches.pop()

    def add_watcher(self, issue_key: str, user_identifier: str) -> dict[str, Any]:
        """Add a user as a watcher to an issue.

        Args:
            issue_key: The issue key (e.g. 'PROJ-123').
            user_identifier: Cloud account ID, email, exact display name
                (prefix a single word with `name=`), or Server/DC username.

        Returns:
            Success confirmation dictionary.
        """
        user = user_identifier
        if self.config.is_cloud:
            user = self._cloud_watcher_id(user_identifier)
        self.jira.issue_add_watcher(path_segment(issue_key), user)
        return {
            "success": True,
            "message": (f"User '{user_identifier}' added as watcher to {issue_key}"),
            "issue_key": issue_key,
            "user": user_identifier,
        }

    def remove_watcher(
        self,
        issue_key: str,
        username: str | None = None,
        account_id: str | None = None,
    ) -> dict[str, Any]:
        """Remove a user from watching an issue.

        Args:
            issue_key: The issue key (e.g. 'PROJ-123').
            username: Username to remove (Server/DC).
            account_id: Account ID to remove (Cloud).

        Returns:
            Success confirmation dictionary.

        Raises:
            ValueError: If the identifier for this deployment is missing.
        """
        if not username and not account_id:
            raise ValueError("Either username or account_id must be provided")

        user_display = account_id if self.config.is_cloud else username
        if not user_display or not user_display.strip():
            required = (
                "account_id for Cloud"
                if self.config.is_cloud
                else "username for Server/DC"
            )
            msg = f"Removing a watcher requires {required}"
            raise ValueError(msg)
        self.jira.issue_delete_watcher(
            path_segment(issue_key), user=username, account_id=account_id
        )
        return {
            "success": True,
            "message": (f"User '{user_display}' removed from watching {issue_key}"),
            "issue_key": issue_key,
            "user": user_display,
        }
