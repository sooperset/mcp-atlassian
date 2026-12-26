"""Module for Confluence page restriction operations."""

import logging
from typing import Any

from requests.exceptions import HTTPError

from ..utils.decorators import handle_auth_errors
from ..utils.urls import path_segment
from .client import ConfluenceClient

logger = logging.getLogger("mcp-atlassian")


class RestrictionsMixin(ConfluenceClient):
    """Mixin for Confluence page restriction operations."""

    @handle_auth_errors("Confluence API")
    def get_page_restrictions(self, page_id: str) -> dict[str, Any]:
        """Get view and edit restrictions for a Confluence page.

        Returns the current restriction lists for the ``read`` and ``update``
        operations.  An empty list for an operation means the page is
        unrestricted for that operation (visible/editable by everyone).

        Args:
            page_id: The ID of the page to query.

        Returns:
            Dict with ``read`` and ``update`` keys, each containing:
            ``{"users": [...account_ids...], "groups": [...group_names...]}``

        Raises:
            MCPAtlassianAuthenticationError: If authentication fails.
            Exception: If the API call fails.
        """
        try:
            result: dict[str, Any] = {
                "read": {"users": [], "groups": []},
                "update": {"users": [], "groups": []},
            }

            adapter = self._v2_adapter
            if adapter:
                group_names: dict[str, str] = {}
                for entry in adapter.get_page_permissions(page_id):
                    operation = entry["operation"]
                    principal = entry["principal"]
                    identifier = principal["principalId"]
                    if principal["principalType"] == "user":
                        result[operation]["users"].append(identifier)
                    elif principal["principalType"] == "group":
                        if identifier not in group_names:
                            group = self.confluence.get(
                                f"{self._v1_rest_base_url()}/rest/api/group/by-id",
                                params={"id": identifier},
                                absolute=True,
                            )
                            group_names[identifier] = group["name"]
                        result[operation]["groups"].append(group_names[identifier])
                    else:
                        raise ValueError("Unknown Confluence permission principal")
                return result

            data = self.confluence.get(
                f"{self._v1_rest_base_url()}/rest/api/content/"
                f"{path_segment(page_id)}/restriction/byOperation",
                absolute=True,
            )

            if not isinstance(data, dict):
                return result

            for operation, op_key in (("read", "read"), ("update", "update")):
                op_data = data.get(operation, {})
                if not isinstance(op_data, dict):
                    continue

                restrictions = op_data.get("restrictions", {})
                if not isinstance(restrictions, dict):
                    continue

                users = restrictions.get("user", {})
                if isinstance(users, dict):
                    for u in users.get("results", []):
                        account_id = (
                            u.get("accountId") or u.get("username") or u.get("name")
                        )
                        if account_id:
                            result[op_key]["users"].append(account_id)

                groups = restrictions.get("group", {})
                if isinstance(groups, dict):
                    for g in groups.get("results", []):
                        group_name = g.get("name")
                        if group_name:
                            result[op_key]["groups"].append(group_name)

            return result
        except HTTPError:
            raise
        except Exception as e:
            logger.error(f"Error fetching restrictions for page {page_id}: {str(e)}")
            raise Exception(
                f"Failed to get restrictions for page {page_id}: {str(e)}"
            ) from e

    def _cloud_group_id(self, name: str) -> str:
        """Resolve an exact group name before issuing the replacement PUT."""
        start = 0
        while True:
            page = self.confluence.get(
                f"{self._v1_rest_base_url()}/rest/api/group/picker",
                params={"query": name, "start": start, "limit": 200},
                absolute=True,
            )
            groups = page["results"]
            for group in groups:
                if group["name"] == name and group.get("id"):
                    return group["id"]
            if not groups or not page.get("_links", {}).get("next"):
                raise ValueError(f"No exact Confluence group match for {name!r}")
            start += len(groups)

    @handle_auth_errors("Confluence API")
    def set_page_restrictions(
        self,
        page_id: str,
        *,
        read_users: list[str] | None = None,
        read_groups: list[str] | None = None,
        edit_users: list[str] | None = None,
        edit_groups: list[str] | None = None,
    ) -> dict[str, Any]:
        """Set view and edit restrictions on a Confluence page.

        Replaces all existing restrictions with the provided lists.
        Passing empty lists for all parameters removes all restrictions
        (makes the page unrestricted).

        Confluence uses ``read`` for view access and ``update`` for edit
        access.  Users are identified by account ID (Cloud) or username
        (Server/DC); groups by group name.

        Args:
            page_id: The ID of the page to restrict.
            read_users: Account IDs (Cloud) / usernames (Server/DC) that may view the page.
            read_groups: Group names that may view the page.
            edit_users: Account IDs / usernames that may edit the page.
            edit_groups: Group names that may edit the page.

        Returns:
            Dict with the updated ``read`` and ``update`` restriction lists,
            in the same format as :meth:`get_page_restrictions`.

        Raises:
            MCPAtlassianAuthenticationError: If authentication fails.
            Exception: If the API call fails.
        """
        try:
            read_users = read_users or []
            read_groups = read_groups or []
            edit_users = edit_users or []
            edit_groups = edit_groups or []

            result = {
                "read": {"users": read_users, "groups": read_groups},
                "update": {"users": edit_users, "groups": edit_groups},
            }
            adapter = self._v2_adapter
            if adapter:
                group_ids = {
                    name: self._cloud_group_id(name)
                    for name in dict.fromkeys(read_groups + edit_groups)
                }
                permissions: list[dict[str, Any]] = []
                for operation, entries in result.items():
                    principals = [
                        {"principalType": "user", "principalId": user}
                        for user in entries["users"]
                    ]
                    principals.extend(
                        {"principalType": "group", "principalId": group_ids[name]}
                        for name in entries["groups"]
                    )
                    if principals:
                        permissions.append(
                            {"operation": operation, "principals": principals}
                        )
                adapter.set_page_permissions(page_id, permissions)
                return result

            payload = [
                {
                    "operation": operation,
                    "restrictions": {
                        "user": [
                            {"type": "known", "username": user}
                            for user in entries["users"]
                        ],
                        "group": [
                            {"type": "group", "name": name}
                            for name in entries["groups"]
                        ],
                    },
                }
                for operation, entries in result.items()
            ]
            response = self.confluence._session.put(
                f"{self._v1_rest_base_url()}/rest/api/content/"
                f"{path_segment(page_id)}/restriction",
                json=payload,
                headers={
                    "Accept": "application/json",
                    "Content-Type": "application/json",
                },
            )
            response.raise_for_status()

            return result
        except HTTPError:
            raise
        except Exception as e:
            logger.error(f"Error setting restrictions for page {page_id}: {str(e)}")
            raise Exception(
                f"Failed to set restrictions for page {page_id}: {str(e)}"
            ) from e
