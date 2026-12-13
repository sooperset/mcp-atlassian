"""Confluence REST API v2 adapter.

This module provides direct v2 API calls for Cloud endpoints where the
corresponding v1 endpoints are deprecated or unavailable.
"""

import logging
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

import requests
from requests.exceptions import HTTPError

from ..utils.truncation import mark_truncated
from ..utils.urls import path_segment
from .utils import emoji_to_hex_id, extract_emoji_from_property

logger = logging.getLogger("mcp-atlassian")

# The tool names sibling moves "above"/"below" (movepage.action's words); the
# REST move endpoint calls them "before"/"after".
_MOVE_POSITIONS = {
    "append": "append",
    "above": "before",
    "below": "after",
    "before": "before",
    "after": "after",
}


# One comment read (a page's footer and inline threads with their replies)
# returns at most this many comments and sends at most this many requests.
MAX_COMMENTS_PER_READ = 200
MAX_COMMENT_REQUESTS_PER_READ = 100
# Any other cursor collection stops after this many pages.
MAX_CURSOR_PAGES = 50


@dataclass
class ReadBudget:
    """Remaining items and requests for one bounded collection read."""

    items: int = MAX_COMMENTS_PER_READ
    requests: int = MAX_COMMENT_REQUESTS_PER_READ
    # An item was seen and left out: more certainly exist.
    truncated: bool = False
    # The read stopped before it could tell whether more exist.
    unverified: bool = False

    @property
    def exhausted(self) -> bool:
        return self.items <= 0 or self.requests <= 0

    def mark(self, items: list[Any]) -> list[Any]:
        """Return ``items``, marked when this read stopped early."""
        if self.truncated or self.unverified:
            return mark_truncated(items, certain=self.truncated)
        return items

    def take_request(self) -> bool:
        if self.requests <= 0:
            return False
        self.requests -= 1
        return True

    def take_item(self) -> bool:
        if self.items <= 0:
            self.truncated = True
            return False
        self.items -= 1
        return True


class ConfluenceV2Adapter:
    """Adapter for Confluence REST API v2 operations."""

    def __init__(self, session: requests.Session, base_url: str) -> None:
        """Initialize the v2 adapter.

        Args:
            session: Authenticated requests session (OAuth configured)
            base_url: Base URL for the Confluence instance
        """
        self.session = session
        self.base_url = base_url

    @staticmethod
    def _user_ref_from_account_id(account_id: str | None) -> dict[str, str] | None:
        """Build a v1-compatible user reference from a v2 account ID."""
        if not account_id:
            return None
        return {"accountId": account_id, "displayName": account_id}

    def _get_space_id(self, space_key: str) -> str:
        """Get space ID from space key using v2 API.

        Args:
            space_key: The space key to look up

        Returns:
            The space ID

        Raises:
            ValueError: If space not found or API error
        """
        try:
            if not space_key or not space_key.strip():
                raise ValueError("Space key is empty")
            # Use v2 spaces endpoint to get space ID
            url = f"{self.base_url}/api/v2/spaces"
            params = {"keys": space_key}

            response = self.session.get(url, params=params)
            response.raise_for_status()

            data = response.json()
            results = data.get("results", [])

            # Take only the space whose key was asked for: the filter may be
            # ignored and other spaces returned.
            match = next(
                (
                    r
                    for r in results
                    if isinstance(r, dict) and r.get("key") == space_key
                ),
                None,
            )
            if match is None:
                raise ValueError(f"Space with key '{space_key}' not found")

            space_id = match.get("id")
            if not space_id:
                raise ValueError(f"No ID found for space '{space_key}'")

            return space_id

        except Exception as e:
            if isinstance(e, HTTPError) and e.response is not None:
                logger.error(
                    f"HTTP error getting space ID for '{space_key}': {e}\n"
                    f"Response: {e.response.text}"
                )
            else:
                logger.error(f"Error getting space ID for '{space_key}': {e}")
            raise ValueError(f"Failed to get space ID for '{space_key}': {e}") from e

    def create_page(
        self,
        space_key: str,
        title: str,
        body: str,
        parent_id: str | None = None,
        representation: str = "storage",
        status: str = "current",
        subtype: str | None = None,
    ) -> dict[str, Any]:
        """Create a page using the v2 API.

        Args:
            space_key: The key of the space to create the page in
            title: The title of the page
            body: The content body in the specified representation
            parent_id: Optional parent page ID
            representation: Content representation format (default: "storage")
            status: Page status (default: "current")
            subtype: Optional page subtype. Use "live" to create a Live Doc.

        Returns:
            The created page data from the API response

        Raises:
            ValueError: If page creation fails
        """
        try:
            # Get space ID from space key
            space_id = self._get_space_id(space_key)

            # Prepare request data for v2 API
            data = {
                "spaceId": space_id,
                "status": status,
                "title": title,
                "body": {
                    "representation": representation,
                    "value": body,
                },
            }

            # Add parent if specified
            if parent_id:
                data["parentId"] = parent_id
            if subtype:
                data["subtype"] = subtype

            # Make the v2 API call
            url = f"{self.base_url}/api/v2/pages"
            response = self.session.post(url, json=data)
            response.raise_for_status()

            result = response.json()
            logger.debug(f"Successfully created page '{title}' with v2 API")

            # Convert v2 response to v1-compatible format for consistency
            return self._convert_v2_to_v1_format(result, space_key)

        except Exception as e:
            if isinstance(e, HTTPError) and e.response is not None:
                logger.error(
                    f"HTTP error creating page '{title}': {e}\n"
                    f"Response: {e.response.text}"
                )
            else:
                logger.error(f"Error creating page '{title}': {e}")
            raise ValueError(f"Failed to create page '{title}': {e}") from e

    def _get_page_version(self, page_id: str) -> int:
        """Get the current version number of a page.

        Args:
            page_id: The ID of the page

        Returns:
            The current version number

        Raises:
            ValueError: If page not found or API error
        """
        try:
            url = f"{self.base_url}/api/v2/pages/{path_segment(page_id)}"
            params = {"body-format": "storage"}

            response = self.session.get(url, params=params)
            response.raise_for_status()

            data = response.json()
            version_number = data.get("version", {}).get("number")

            if version_number is None:
                raise ValueError(f"No version number found for page '{page_id}'")

            return version_number

        except Exception as e:
            if isinstance(e, HTTPError) and e.response is not None:
                logger.error(
                    f"HTTP error getting page version for '{page_id}': {e}\n"
                    f"Response: {e.response.text}"
                )
            else:
                logger.error(f"Error getting page version for '{page_id}': {e}")
            raise ValueError(f"Failed to get page version for '{page_id}': {e}") from e

    def update_page(
        self,
        page_id: str,
        title: str,
        body: str,
        representation: str = "storage",
        version_comment: str = "",
        status: str = "current",
    ) -> dict[str, Any]:
        """Update a page using the v2 API.

        Args:
            page_id: The ID of the page to update
            title: The new title of the page
            body: The new content body in the specified representation
            representation: Content representation format (default: "storage")
            version_comment: Optional comment for this version
            status: Page status (default: "current")

        Returns:
            The updated page data from the API response

        Raises:
            ValueError: If page update fails
        """
        try:
            # Get current version and increment it
            current_version = self._get_page_version(page_id)
            new_version = current_version + 1

            # Prepare request data for v2 API
            data = {
                "id": page_id,
                "status": status,
                "title": title,
                "body": {
                    "representation": representation,
                    "value": body,
                },
                "version": {
                    "number": new_version,
                },
            }

            # Add version comment if provided
            if version_comment:
                data["version"]["message"] = version_comment

            # Make the v2 API call
            url = f"{self.base_url}/api/v2/pages/{path_segment(page_id)}"
            response = self.session.put(url, json=data)
            response.raise_for_status()

            result = response.json()
            logger.debug(f"Successfully updated page '{title}' with v2 API")

            # Convert v2 response to v1-compatible format for consistency
            # For update, we need to extract space key from the result
            space_id = result.get("spaceId")
            space_key = self._get_space_key_from_id(space_id) if space_id else "unknown"

            return self._convert_v2_to_v1_format(result, space_key)

        except Exception as e:
            if isinstance(e, HTTPError) and e.response is not None:
                logger.error(
                    f"HTTP error updating page '{page_id}': {e}\n"
                    f"Response: {e.response.text}"
                )
            else:
                logger.error(f"Error updating page '{page_id}': {e}")
            raise ValueError(f"Failed to update page '{page_id}': {e}") from e

    def _get_space_from_id(self, space_id: str) -> dict[str, str]:
        """Get space metadata from space ID using v2 API.

        Args:
            space_id: The space ID to look up

        Returns:
            Space metadata containing at least ``id`` and ``key``.

        Raises:
            ValueError: If space not found or API error
        """
        try:
            # Use v2 spaces endpoint to get space key
            url = f"{self.base_url}/api/v2/spaces/{path_segment(space_id)}"

            response = self.session.get(url)
            response.raise_for_status()

            data: dict[str, Any] = response.json()
            space_key = data.get("key")

            if not space_key:
                raise ValueError(f"No key found for space ID '{space_id}'")

            return {
                "id": space_id,
                "key": str(space_key),
                "name": str(data.get("name") or f"Space {space_key}"),
            }

        except Exception as e:
            if isinstance(e, HTTPError) and e.response is not None:
                logger.error(
                    f"HTTP error getting space key for ID '{space_id}': {e}\n"
                    f"Response: {e.response.text}"
                )
            else:
                logger.error(f"Error getting space key for ID '{space_id}': {e}")
            # Return the space_id as fallback
            return {"id": space_id, "key": space_id, "name": f"Space {space_id}"}

    def _get_space_key_from_id(self, space_id: str) -> str:
        """Get space key from space ID using v2 API."""
        return self._get_space_from_id(space_id)["key"]

    def get_page(
        self,
        page_id: str,
        expand: str | None = None,
    ) -> dict[str, Any]:
        """Get a page using the v2 API.

        Args:
            page_id: The ID of the page to retrieve
            expand: Fields to expand in the response (not used in v2 API, for compatibility only)

        Returns:
            The page data from the API response in v1-compatible format

        Raises:
            ValueError: If page retrieval fails
        """
        try:
            # Make the v2 API call to get the page
            url = f"{self.base_url}/api/v2/pages/{path_segment(page_id)}"

            # Convert v1 expand parameters to v2 format
            params = {"body-format": "storage"}

            response = self.session.get(url, params=params)
            response.raise_for_status()

            v2_response = response.json()
            logger.debug(f"Successfully retrieved page '{page_id}' with v2 API")

            # Get space key from space ID
            space_id = v2_response.get("spaceId")
            space_key = self._get_space_key_from_id(space_id) if space_id else "unknown"

            # Convert v2 response to v1-compatible format
            v1_compatible = self._convert_v2_to_v1_format(v2_response, space_key)

            # Add body.storage structure if body content exists
            if "body" in v2_response and v2_response["body"].get("storage"):
                storage_value = v2_response["body"]["storage"].get("value", "")
                v1_compatible["body"] = {
                    "storage": {"value": storage_value, "representation": "storage"}
                }

            # Add space information with more details
            if space_id:
                v1_compatible["space"] = {
                    "key": space_key,
                    "id": space_id,
                }

            return v1_compatible

        except Exception as e:
            if isinstance(e, HTTPError) and e.response is not None:
                logger.error(
                    f"HTTP error getting page '{page_id}': {e}\n"
                    f"Response: {e.response.text}"
                )
            else:
                logger.error(f"Error getting page '{page_id}': {e}")
            raise ValueError(f"Failed to get page '{page_id}': {e}") from e

    def get_pages_metadata(self, page_ids: list[str]) -> list[dict[str, Any]]:
        """Get body-free page metadata by ID, with batched space resolution.

        Args:
            page_ids: IDs of pages already selected for the caller's result.

        Returns:
            Visible pages in v1-compatible format, without page bodies.

        Raises:
            HTTPError: If the metadata request fails.
            ValueError: If metadata pagination cycles or exceeds its request bound.
        """
        unique_ids = list(dict.fromkeys(page_ids))
        metadata: list[dict[str, Any]] = []
        spaces: dict[str, dict[str, str]] = {}
        for start in range(0, len(unique_ids), 100):
            batch = unique_ids[start : start + 100]
            remaining = set(batch)
            cursor: str | None = None
            seen_cursors: set[str] = set()
            for _ in range(len(batch) + 1):
                params: dict[str, Any] = {"id": batch, "limit": len(batch)}
                if cursor is not None:
                    params["cursor"] = cursor
                response = self.session.get(
                    f"{self.base_url}/api/v2/pages", params=params
                )
                response.raise_for_status()
                data = response.json()
                for page in data.get("results", []):
                    page_id = str(page.get("id", ""))
                    if page_id not in remaining:
                        continue
                    remaining.remove(page_id)
                    space_id = str(page.get("spaceId") or "")
                    if space_id and space_id not in spaces:
                        spaces[space_id] = self._get_space_from_id(space_id)
                    space = spaces.get(space_id, {})
                    converted = self._convert_v2_to_v1_format(
                        page, space.get("key", "")
                    )
                    if space:
                        converted["space"] = space
                    converted.pop("body", None)
                    metadata.append(converted)

                next_link = (data.get("_links") or {}).get("next")
                if not next_link and isinstance(response.links, dict):
                    next_link = response.links.get("next", {}).get("url")
                if not remaining or not next_link:
                    break
                cursor = parse_qs(urlparse(next_link).query).get("cursor", [None])[0]
                if not cursor or cursor in seen_cursors:
                    raise ValueError("Invalid or repeated page metadata cursor")
                seen_cursors.add(cursor)
            else:
                raise ValueError("Page metadata pagination exceeded its request limit")
        return metadata

    def get_spaces(self, start: int = 0, limit: int = 10) -> dict[str, Any]:
        """List spaces using the v2 API, in the v1 ``get_all_spaces`` shape.

        Confluence Cloud has removed ``GET /rest/api/space`` from the OAuth
        gateway (410 Gone). ``GET /spaces`` pages by cursor, not by offset, so
        the listing is read from the beginning and the ``start`` offset is
        applied to what comes back.

        Args:
            start: Number of spaces to skip
            limit: Maximum number of spaces to return

        Returns:
            A v1-compatible dict with ``results``, ``start``, ``limit``,
            ``size`` and, when more spaces follow, ``_links.next``.

        Raises:
            ValueError: If the request fails
        """
        try:
            start = max(0, start)
            limit = max(0, limit)
            wanted = start + limit
            url = f"{self.base_url}/api/v2/spaces"
            spaces: list[dict[str, Any]] = []
            cursor: str | None = None
            seen_cursors: set[str] = set()
            has_more = False

            pages_read = 0
            while len(spaces) < wanted:
                if pages_read >= MAX_CURSOR_PAGES:
                    logger.warning("Stopping space pagination at the read limit")
                    has_more = True
                    break
                pages_read += 1
                params: dict[str, Any] = {"limit": min(250, wanted - len(spaces))}
                if cursor is not None:
                    params["cursor"] = cursor

                response = self.session.get(url, params=params)
                response.raise_for_status()
                data = response.json()
                batch = data.get("results", [])
                if isinstance(batch, list):
                    spaces.extend(item for item in batch if isinstance(item, dict))

                cursor = self._comment_next_cursor(response, data)
                has_more = bool(cursor)
                if not cursor or cursor in seen_cursors:
                    break
                seen_cursors.add(cursor)

            results = [
                self._convert_v2_space_to_v1_format(space)
                for space in spaces[start:wanted]
            ]
            result: dict[str, Any] = {
                "results": results,
                "start": start,
                "limit": limit,
                "size": len(results),
                "_links": {},
            }
            if (has_more or len(spaces) > wanted) and results:
                result["_links"]["next"] = (
                    f"/rest/api/space?start={start + len(results)}&limit={limit}"
                )
            elif has_more:
                # A next link here would repeat the same start; say why the
                # listing stopped instead.
                result["truncated"] = True
                result["hint"] = (
                    "The space listing stopped at its read limit without "
                    "returning spaces for this start; it may have more spaces."
                )
            logger.debug(f"Retrieved {len(results)} spaces (start={start})")
            return result

        except Exception as e:
            if isinstance(e, HTTPError) and e.response is not None:
                logger.error(
                    f"HTTP error listing spaces: {e}\nResponse: {e.response.text}"
                )
            else:
                logger.error(f"Error listing spaces: {e}")
            raise ValueError(f"Failed to list spaces: {e}") from e

    @staticmethod
    def _convert_v2_space_to_v1_format(space: dict[str, Any]) -> dict[str, Any]:
        """Convert a v2 space to the fields the v1 space listing returns."""
        raw_id = space.get("id")
        space_id: Any = raw_id
        if isinstance(raw_id, str) and raw_id.isdigit():
            # v1 returns the id as a number, v2 as a string.
            space_id = int(raw_id)
        links = space.get("_links")
        webui = links.get("webui") if isinstance(links, dict) else None
        key = space.get("key")
        converted: dict[str, Any] = {
            "id": space_id,
            "key": key,
            "name": space.get("name"),
            "type": space.get("type"),
            "status": space.get("status"),
            "_links": {"webui": webui or (f"/spaces/{key}" if key else None)},
        }
        homepage_id = space.get("homepageId")
        if homepage_id:
            converted["homepage"] = {"id": str(homepage_id)}
        return converted

    def get_space_pages_for_tree(self, space_key: str, limit: int) -> dict[str, Any]:
        """List a space's current pages for a page tree using the v2 API.

        Confluence Cloud has removed the v1 space page listing from the OAuth
        gateway (410 Gone). This reads ``/spaces/{id}/pages`` cursor by cursor
        until ``limit`` pages are collected or the listing ends.

        Args:
            space_key: The key of the space
            limit: Maximum number of pages to collect

        Returns:
            Dict with ``pages`` (id, title, parent_id, position per page) and
            ``has_more`` (True when the listing had more pages than ``limit``).

        Raises:
            ValueError: If the space is unknown or a request fails
        """
        try:
            space_id = self._get_space_id(space_key)
            url = f"{self.base_url}/api/v2/spaces/{path_segment(space_id)}/pages"
            pages: list[dict[str, Any]] = []
            cursor: str | None = None
            seen_cursors: set[str] = set()
            has_more = False
            pages_read = 0

            while True:
                if pages_read >= MAX_CURSOR_PAGES:
                    logger.warning(
                        "Stopping page-tree pagination for '%s' at the read limit",
                        space_key,
                    )
                    has_more = True
                    break
                pages_read += 1
                params: dict[str, Any] = {
                    "status": "current",
                    "limit": max(1, min(250, limit - len(pages))),
                }
                if cursor is not None:
                    params["cursor"] = cursor

                response = self.session.get(url, params=params)
                response.raise_for_status()
                data = response.json()

                for item in data.get("results", []):
                    if not isinstance(item, dict):
                        continue
                    parent_id = item.get("parentId")
                    pages.append(
                        {
                            "id": str(item.get("id", "")),
                            "title": item.get("title") or "Untitled",
                            "parent_id": str(parent_id) if parent_id else None,
                            "position": item.get("position"),
                        }
                    )

                cursor = self._comment_next_cursor(response, data)
                if not cursor:
                    break
                if len(pages) >= limit:
                    has_more = True
                    break
                if cursor in seen_cursors:
                    logger.warning("Stopping pagination after repeated cursor")
                    has_more = True
                    break
                seen_cursors.add(cursor)

            logger.debug(f"Retrieved {len(pages)} pages for space '{space_key}' tree")
            return {"pages": pages[:limit], "has_more": has_more}

        except Exception as e:
            if isinstance(e, HTTPError) and e.response is not None:
                logger.error(
                    f"HTTP error listing pages for space '{space_key}': {e}\n"
                    f"Response: {e.response.text}"
                )
            else:
                logger.error(f"Error listing pages for space '{space_key}': {e}")
            raise ValueError(
                f"Failed to list pages for space '{space_key}': {e}"
            ) from e

    def get_page_direct_children(
        self,
        page_id: str,
        *,
        limit: int | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Get a page's direct children using the v2 API.

        Args:
            page_id: The ID of the page whose direct children to retrieve.
            limit: Optional maximum number of direct children to return.
            cursor: Optional pagination cursor.

        Returns:
            The direct-children response from the v2 API.

        Raises:
            ValueError: If the request fails.
        """
        try:
            url = (
                f"{self.base_url}/api/v2/pages/{path_segment(page_id)}/direct-children"
            )
            params: dict[str, Any] = {}

            if limit is not None:
                params["limit"] = limit
            if cursor is not None:
                params["cursor"] = cursor

            response = self.session.get(url, params=params or None)
            response.raise_for_status()

            logger.debug(
                "Successfully retrieved direct children for page "
                f"'{page_id}' with v2 API"
            )

            data: dict[str, Any] = response.json()
            response_links = getattr(response, "links", None)
            if isinstance(response_links, dict):
                next_link_data = response_links.get("next", {})
                next_link = (
                    next_link_data.get("url")
                    if isinstance(next_link_data, dict)
                    else None
                )
                if next_link:
                    links = data.get("_links", {})
                    if not isinstance(links, dict):
                        links = {}
                    links.setdefault("next", next_link)
                    data["_links"] = links

            results = data.get("results", [])
            if isinstance(results, list):
                spaces_by_id: dict[str, dict[str, str]] = {}
                normalized_results: list[dict[str, Any]] = []

                for item in results:
                    if not isinstance(item, dict):
                        continue

                    normalized_item = dict(item)
                    space_id = normalized_item.get("spaceId")

                    if space_id is not None and str(space_id):
                        space_id_str = str(space_id)
                        if space_id_str not in spaces_by_id:
                            spaces_by_id[space_id_str] = self._get_space_from_id(
                                space_id_str
                            )

                        normalized_item["space"] = spaces_by_id[space_id_str]

                    normalized_results.append(normalized_item)

                data["results"] = normalized_results

            return data

        except Exception as e:
            if isinstance(e, HTTPError) and e.response is not None:
                logger.error(
                    f"HTTP error getting direct children for page '{page_id}': {e}\n"
                    f"Response: {e.response.text}"
                )
            else:
                logger.error(f"Error getting direct children for page '{page_id}': {e}")
            error_msg = f"Failed to get direct children for page '{page_id}': {e}"
            raise ValueError(error_msg) from e

    def delete_page(self, page_id: str) -> bool:
        """Delete a page using the v2 API.

        Args:
            page_id: The ID of the page to delete

        Returns:
            True if the page was successfully deleted, False otherwise

        Raises:
            ValueError: If page deletion fails
        """
        try:
            # Make the v2 API call to delete the page
            url = f"{self.base_url}/api/v2/pages/{path_segment(page_id)}"
            response = self.session.delete(url)
            response.raise_for_status()

            logger.debug(f"Successfully deleted page '{page_id}' with v2 API")

            # Check if status code indicates success (204 No Content is typical for deletes)
            if response.status_code in [200, 204]:
                return True

            # If we get here, it's an unexpected success status
            logger.warning(
                f"Delete page returned unexpected status {response.status_code}"
            )
            return True

        except Exception as e:
            if isinstance(e, HTTPError) and e.response is not None:
                logger.error(
                    f"HTTP error deleting page '{page_id}': {e}\n"
                    f"Response: {e.response.text}"
                )
            else:
                logger.error(f"Error deleting page '{page_id}': {e}")
            raise ValueError(f"Failed to delete page '{page_id}': {e}") from e

    def _convert_v2_to_v1_format(
        self, v2_response: dict[str, Any], space_key: str
    ) -> dict[str, Any]:
        """Convert v2 API response to v1-compatible format.

        This ensures compatibility with existing code that expects v1 response format.

        Args:
            v2_response: The response from v2 API
            space_key: The space key (needed since v2 response uses space ID)

        Returns:
            Response formatted like v1 API for compatibility
        """
        version = v2_response.get("version") or {}
        version_author = self._user_ref_from_account_id(version.get("authorId"))
        version_data: dict[str, Any] = {
            "number": version.get("number", 1),
        }
        if version_created_at := version.get("createdAt"):
            version_data["when"] = version_created_at
        if version_message := version.get("message"):
            version_data["message"] = version_message
        if version_author:
            version_data["by"] = version_author

        # Map v2 response fields to v1 format
        v1_compatible = {
            "id": v2_response.get("id"),
            "type": "page",
            "status": v2_response.get("status"),
            "title": v2_response.get("title"),
            "space": {
                "key": space_key,
                "id": v2_response.get("spaceId"),
            },
            "version": version_data,
            "_links": v2_response.get("_links", {}),
        }

        history: dict[str, Any] = {}
        if created_at := v2_response.get("createdAt"):
            history["createdDate"] = created_at
        if created_by := self._user_ref_from_account_id(v2_response.get("authorId")):
            history["createdBy"] = created_by
        if version_created_at or version_author:
            history["lastUpdated"] = {}
            if version_created_at:
                history["lastUpdated"]["when"] = version_created_at
            if version_author:
                history["lastUpdated"]["by"] = version_author
        if history:
            v1_compatible["history"] = history

        # Add body if present in v2 response
        if "body" in v2_response:
            v1_compatible["body"] = {
                "storage": {
                    "value": v2_response["body"].get("storage", {}).get("value", ""),
                    "representation": "storage",
                }
            }

        if "subtype" in v2_response:
            v1_compatible["subtype"] = v2_response["subtype"]

        return v1_compatible

    def create_footer_comment(
        self,
        *,
        page_id: str | None = None,
        parent_comment_id: str | None = None,
        body: str,
        representation: str = "storage",
    ) -> dict[str, Any]:
        """Create a footer comment using the v2 API.

        Either page_id (for top-level comments) or parent_comment_id (for replies)
        must be provided, but not both.

        Args:
            page_id: The page ID for top-level comments
            parent_comment_id: The parent comment ID for replies
            body: The comment content
            representation: Content representation format (default: "storage")

        Returns:
            The created comment data in v1-compatible format

        Raises:
            ValueError: If both or neither params provided, or if creation fails
        """
        if page_id and parent_comment_id:
            raise ValueError("page_id and parent_comment_id are mutually exclusive")
        if not page_id and not parent_comment_id:
            raise ValueError("Either page_id or parent_comment_id must be provided")

        try:
            data: dict[str, Any] = {
                "body": {
                    "representation": representation,
                    "value": body,
                },
            }

            if page_id:
                data["pageId"] = page_id
            else:
                data["parentCommentId"] = parent_comment_id

            url = f"{self.base_url}/api/v2/footer-comments"
            response = self.session.post(url, json=data)
            response.raise_for_status()

            result = response.json()
            logger.debug("Successfully created footer comment with v2 API")

            converted = self._convert_v2_comment_to_v1_format(result)
            if not converted["body"]["view"]["value"]:
                comment_id = result.get("id")
                if comment_id:
                    refreshed = self.get_footer_comment(str(comment_id))
                    if refreshed:
                        converted = self._convert_v2_comment_to_v1_format(refreshed)

            return converted

        except Exception as e:
            if isinstance(e, ValueError | HTTPError):
                raise
            logger.error(f"Error creating footer comment: {e}")
            raise ValueError(f"Failed to create footer comment: {e}") from e

    def get_footer_comment(self, comment_id: str) -> dict[str, Any] | None:
        """Fetch a footer comment body after an incomplete create response.

        Args:
            comment_id: The ID of the created footer comment.

        Returns:
            The raw v2 comment response, or None if refresh fails.
        """
        try:
            url = f"{self.base_url}/api/v2/footer-comments/{path_segment(comment_id)}"
            response = self.session.get(url, params={"body-format": "storage"})
            response.raise_for_status()
            return response.json()
        except (requests.RequestException, ValueError, TypeError) as e:
            logger.debug(
                "Failed to refresh footer comment %s after create: %s",
                comment_id,
                e,
            )
            return None

    def get_inline_comments(
        self,
        page_id: str,
        status: str | None = None,
        *,
        budget: ReadBudget | None = None,
    ) -> list[dict[str, Any]]:
        """Get the inline comment threads for a page using the v2 API.

        Args:
            page_id: The ID of the page to get inline comments from
            status: Optional filter - "open" or "resolved"
            budget: Item and request limit for this read (default limits
                when omitted); shared when several reads make up one call

        Returns:
            Root comments and replies in a flat, v1-compatible list

        Raises:
            ValueError: If the API request fails
        """
        try:
            url = (
                f"{self.base_url}/api/v2/pages/{path_segment(page_id)}/inline-comments"
            )
            params: dict[str, Any] = {"body-format": "storage"}
            if status:
                params["status"] = status

            if budget is None:
                budget = ReadBudget()
            root_comments = self._get_all_comment_results(
                url, params=params, budget=budget
            )
            comments: list[dict[str, Any]] = []
            pending_parent_ids: list[str] = []
            seen_comment_ids: set[str] = set()

            for root_comment in root_comments:
                comment = dict(root_comment)
                comment_id = comment.get("id")
                if comment_id is not None:
                    comment_id = str(comment_id)
                    if comment_id in seen_comment_ids:
                        continue
                    seen_comment_ids.add(comment_id)
                    pending_parent_ids.append(comment_id)
                comments.append(comment)

            parent_index = 0
            while parent_index < len(pending_parent_ids):
                if budget.exhausted:
                    # Replies of the remaining comments were not checked.
                    budget.unverified = True
                    break
                parent_id = pending_parent_ids[parent_index]
                parent_index += 1
                children_url = (
                    f"{self.base_url}/api/v2/inline-comments/"
                    f"{path_segment(parent_id)}/children"
                )
                children = self._get_all_comment_results(
                    children_url,
                    params={"body-format": "storage"},
                    budget=budget,
                )

                for raw_child in children:
                    child = dict(raw_child)
                    child.setdefault("parentCommentId", parent_id)
                    child_id = child.get("id")
                    if child_id is not None:
                        child_id = str(child_id)
                        if child_id in seen_comment_ids:
                            continue
                        seen_comment_ids.add(child_id)
                        pending_parent_ids.append(child_id)
                    comments.append(child)

            converted = [
                self._convert_v2_inline_comment_to_v1_format(comment)
                for comment in comments
            ]
            return budget.mark(converted)

        except HTTPError as e:
            if e.response is not None:
                logger.error(
                    f"HTTP error getting inline comments for page '{page_id}': {e}\n"
                    f"Response: {e.response.text}"
                )
            else:
                logger.error(f"Error getting inline comments for page '{page_id}': {e}")
            msg = f"Failed to get inline comments for page '{page_id}': {e}"
            raise ValueError(msg) from e
        except (
            requests.RequestException,
            ValueError,
            TypeError,
            AttributeError,
        ) as e:
            logger.error(f"Error getting inline comments for page '{page_id}': {e}")
            msg = f"Failed to get inline comments for page '{page_id}': {e}"
            raise ValueError(msg) from e

    def get_footer_comments(
        self, page_id: str, *, budget: ReadBudget | None = None
    ) -> list[dict[str, Any]]:
        """Get the footer comment threads for a page using the v2 API.

        Confluence Cloud has removed ``GET /rest/api/content/{id}/child/comment``
        from the OAuth gateway (410 Gone), so footer comments are read from
        ``/pages/{id}/footer-comments`` and each thread's ``/children``.

        Args:
            page_id: The ID of the page to get footer comments from
            budget: Item and request limit for this read (default limits
                when omitted); shared when several reads make up one call

        Returns:
            Root comments and replies in a flat, v1-compatible list

        Raises:
            ValueError: If the API request fails
        """
        try:
            url = (
                f"{self.base_url}/api/v2/pages/{path_segment(page_id)}/footer-comments"
            )
            params: dict[str, Any] = {"body-format": "storage"}

            if budget is None:
                budget = ReadBudget()
            root_comments = self._get_all_comment_results(
                url, params=params, budget=budget
            )
            comments: list[dict[str, Any]] = []
            pending_parent_ids: list[str] = []
            seen_comment_ids: set[str] = set()

            for root_comment in root_comments:
                comment = dict(root_comment)
                comment_id = comment.get("id")
                if comment_id is not None:
                    comment_id = str(comment_id)
                    if comment_id in seen_comment_ids:
                        continue
                    seen_comment_ids.add(comment_id)
                    pending_parent_ids.append(comment_id)
                comments.append(comment)

            parent_index = 0
            while parent_index < len(pending_parent_ids):
                if budget.exhausted:
                    # Replies of the remaining comments were not checked.
                    budget.unverified = True
                    break
                parent_id = pending_parent_ids[parent_index]
                parent_index += 1
                children_url = (
                    f"{self.base_url}/api/v2/footer-comments/"
                    f"{path_segment(parent_id)}/children"
                )
                children = self._get_all_comment_results(
                    children_url,
                    params={"body-format": "storage"},
                    budget=budget,
                )

                for raw_child in children:
                    child = dict(raw_child)
                    child.setdefault("parentCommentId", parent_id)
                    child_id = child.get("id")
                    if child_id is not None:
                        child_id = str(child_id)
                        if child_id in seen_comment_ids:
                            continue
                        seen_comment_ids.add(child_id)
                        pending_parent_ids.append(child_id)
                    comments.append(child)

            converted = [self._convert_v2_comment_to_v1_format(c) for c in comments]
            return budget.mark(converted)

        except HTTPError as e:
            if e.response is not None:
                logger.error(
                    f"HTTP error getting footer comments for page '{page_id}': {e}\n"
                    f"Response: {e.response.text}"
                )
            else:
                logger.error(f"Error getting footer comments for page '{page_id}': {e}")
            msg = f"Failed to get footer comments for page '{page_id}': {e}"
            raise ValueError(msg) from e
        except (
            requests.RequestException,
            ValueError,
            TypeError,
            AttributeError,
        ) as e:
            logger.error(f"Error getting footer comments for page '{page_id}': {e}")
            msg = f"Failed to get footer comments for page '{page_id}': {e}"
            raise ValueError(msg) from e

    @staticmethod
    def _comment_next_cursor(
        response: requests.Response, data: dict[str, Any]
    ) -> str | None:
        """Extract a Confluence v2 cursor from JSON or the Link header."""
        next_url: str | None = None
        links = data.get("_links")
        if isinstance(links, dict) and isinstance(links.get("next"), str):
            next_url = links["next"]

        if not next_url:
            response_links = getattr(response, "links", None)
            if isinstance(response_links, dict):
                next_link = response_links.get("next")
                if isinstance(next_link, dict) and isinstance(
                    next_link.get("url"), str
                ):
                    next_url = next_link["url"]

        if not next_url:
            return None

        return parse_qs(urlparse(next_url).query).get("cursor", [None])[0]

    def _get_all_comment_results(
        self,
        url: str,
        *,
        params: dict[str, Any],
        budget: ReadBudget | None = None,
    ) -> list[dict[str, Any]]:
        """Read the cursor pages of a v2 comment collection, within ``budget``."""
        return self._get_all_cursor_results(url, params=params, budget=budget)

    def _get_all_cursor_results(
        self,
        url: str,
        *,
        params: dict[str, Any],
        budget: ReadBudget | None = None,
        max_pages: int = MAX_CURSOR_PAGES,
    ) -> list[dict[str, Any]]:
        """Read cursor pages from a v2 collection endpoint.

        Stops at the end of the collection, on a repeated cursor, after
        ``max_pages`` pages, or when ``budget`` runs out of items or requests.
        """
        results: list[dict[str, Any]] = []
        cursor: str | None = None
        seen_cursors: set[str | None] = set()
        pages = 0

        while True:
            if cursor in seen_cursors:
                logger.warning("Stopping pagination after repeated cursor '%s'", cursor)
                return self._stopped_early(results, budget)
            if pages >= max_pages or (budget is not None and not budget.take_request()):
                logger.warning("Stopping pagination of %s at the read limit", url)
                return self._stopped_early(results, budget)
            seen_cursors.add(cursor)
            pages += 1
            request_params = dict(params)
            if cursor is not None:
                request_params["cursor"] = cursor

            response = self.session.get(url, params=request_params)
            response.raise_for_status()
            data = response.json()
            page_results = data.get("results", [])
            if not isinstance(page_results, list):
                return results
            for item in page_results:
                if not isinstance(item, dict):
                    continue
                if budget is not None and not budget.take_item():
                    return mark_truncated(results, certain=True)
                results.append(item)

            cursor = self._comment_next_cursor(response, data)
            if not cursor:
                return results

    @staticmethod
    def _stopped_early(
        results: list[dict[str, Any]], budget: ReadBudget | None
    ) -> list[dict[str, Any]]:
        """Mark a read that stopped before it could tell whether more exist."""
        if budget is not None:
            budget.unverified = True
        return mark_truncated(results, certain=False)

    def get_page_labels(self, page_id: str) -> dict[str, Any]:
        """Get a page's labels using the v2 API.

        Reads every cursor page of ``GET /pages/{id}/labels`` and returns the
        labels in the v1 ``{"results": [...]}`` shape, with ``label`` mirrored
        from ``name`` as the v1 endpoint does, so callers built for v1 keep
        working.

        Args:
            page_id: The ID of the page whose labels to retrieve.

        Returns:
            A v1-compatible dict with a ``results`` list of label dicts.

        Raises:
            ValueError: If the request fails.
        """
        try:
            url = f"{self.base_url}/api/v2/pages/{path_segment(page_id)}/labels"
            raw_labels = self._get_all_cursor_results(url, params={"limit": 250})
            results = [
                {
                    "id": str(label.get("id", "")),
                    "prefix": label.get("prefix", "global"),
                    "name": label.get("name", ""),
                    "label": label.get("name", ""),
                }
                for label in raw_labels
            ]
            logger.debug(f"Retrieved {len(results)} labels for page '{page_id}'")
            return {"results": results, "size": len(results)}

        except Exception as e:
            if isinstance(e, HTTPError) and e.response is not None:
                logger.error(
                    f"HTTP error getting labels for page '{page_id}': {e}\n"
                    f"Response: {e.response.text}"
                )
            else:
                logger.error(f"Error getting labels for page '{page_id}': {e}")
            raise ValueError(f"Failed to get labels for page '{page_id}': {e}") from e

    def create_inline_comment(
        self,
        *,
        page_id: str,
        body: str,
        text_selection: str,
        text_selection_match_count: int = 1,
        text_selection_match_index: int = 0,
        representation: str = "storage",
    ) -> dict[str, Any]:
        """Create an inline comment anchored to a text selection using the v2 API.

        Args:
            page_id: The ID of the page to add the inline comment to
            body: The comment content
            text_selection: The text on the page to anchor the comment to
            text_selection_match_count: Total number of times the text
                appears on the page
            text_selection_match_index: Zero-based index of which occurrence
                to anchor to
            representation: Content representation format (default: "storage")

        Returns:
            The created inline comment data in v1-compatible format

        Raises:
            ValueError: If creation fails
        """
        try:
            data: dict[str, Any] = {
                "pageId": page_id,
                "body": {
                    "representation": representation,
                    "value": body,
                },
                "inlineCommentProperties": {
                    "textSelection": text_selection,
                    "textSelectionMatchCount": text_selection_match_count,
                    "textSelectionMatchIndex": text_selection_match_index,
                },
            }

            url = f"{self.base_url}/api/v2/inline-comments"
            response = self.session.post(url, json=data)
            response.raise_for_status()

            result = response.json()
            logger.debug("Successfully created inline comment with v2 API")

            return self._convert_v2_inline_comment_to_v1_format(result)

        except HTTPError as e:
            if e.response is not None:
                logger.error(
                    f"HTTP error creating inline comment: {e}\n"
                    f"Response: {e.response.text}"
                )
            else:
                logger.error(f"Error creating inline comment: {e}")
            msg = f"Failed to create inline comment: {e}"
            raise ValueError(msg) from e
        except (requests.RequestException, ValueError, TypeError) as e:
            logger.error(f"Error creating inline comment: {e}")
            msg = f"Failed to create inline comment: {e}"
            raise ValueError(msg) from e

    def is_inline_comment(self, comment_id: str) -> bool:
        """Check whether a comment is an inline comment using the v2 API.

        Args:
            comment_id: The ID of the comment to check

        Returns:
            True if the comment is an inline comment, False if v2 does not
            know it as one (404)

        Raises:
            requests.RequestException: If the lookup fails for another reason
        """
        url = f"{self.base_url}/api/v2/inline-comments/{path_segment(comment_id)}"
        response = self.session.get(url)
        try:
            response.raise_for_status()
        except HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return False
            raise
        return True

    def create_inline_comment_reply(
        self,
        *,
        parent_comment_id: str,
        body: str,
        representation: str = "storage",
    ) -> dict[str, Any]:
        """Reply to an inline comment thread using the v2 API.

        Args:
            parent_comment_id: The ID of the inline comment to reply to
            body: The reply content
            representation: Content representation format (default: "storage")

        Returns:
            The created inline comment data in v1-compatible format

        Raises:
            ValueError: If creation fails
        """
        try:
            data: dict[str, Any] = {
                "parentCommentId": parent_comment_id,
                "body": {
                    "representation": representation,
                    "value": body,
                },
            }

            url = f"{self.base_url}/api/v2/inline-comments"
            response = self.session.post(url, json=data)
            response.raise_for_status()

            result = response.json()
            logger.debug("Successfully created inline comment reply with v2 API")

            return self._convert_v2_inline_comment_to_v1_format(result)

        except (requests.RequestException, ValueError, TypeError) as e:
            logger.error(f"Error creating inline comment reply: {e}")
            msg = f"Failed to create inline comment reply: {e}"
            raise ValueError(msg) from e

    def _convert_v2_inline_comment_to_v1_format(
        self, v2_response: dict[str, Any]
    ) -> dict[str, Any]:
        """Convert v2 inline comment response to v1-compatible format.

        Args:
            v2_response: The response from the v2 inline-comments API

        Returns:
            Response formatted like v1 API for compatibility
        """
        body_value = v2_response.get("body", {}).get("storage", {}).get("value", "")

        v1_compatible: dict[str, Any] = {
            "id": v2_response.get("id"),
            "type": "comment",
            "status": v2_response.get("status"),
            "title": v2_response.get("title"),
            "body": {
                "view": {
                    "value": body_value,
                    "representation": "view",
                },
                # v2 returns storage only; keep it under its own name so
                # callers that must not use rendered views can pick it.
                "storage": {
                    "value": body_value,
                    "representation": "storage",
                },
            },
            "version": v2_response.get("version", {}),
            "_links": v2_response.get("_links", {}),
            "extensions": {"location": "inline"},
            "created": v2_response.get("version", {}).get("createdAt", ""),
            "updated": v2_response.get("version", {}).get("createdAt", ""),
        }

        if author := v2_response.get("author"):
            v1_compatible["author"] = author

        for field in (
            "inlineCommentProperties",
            "properties",
            "resolutionStatus",
            "parentCommentId",
        ):
            if field in v2_response:
                v1_compatible[field] = v2_response[field]

        return v1_compatible

    def _convert_v2_comment_to_v1_format(
        self, v2_response: dict[str, Any]
    ) -> dict[str, Any]:
        """Convert v2 comment response to v1-compatible format.

        Maps body.storage.value → body.view.value since
        ConfluenceComment.from_api_response reads from body.view.value.

        Args:
            v2_response: The response from v2 API

        Returns:
            Response formatted like v1 API for compatibility
        """
        body_value = v2_response.get("body", {}).get("storage", {}).get("value", "")

        v1_compatible: dict[str, Any] = {
            "id": v2_response.get("id"),
            "type": "comment",
            "status": v2_response.get("status"),
            "title": v2_response.get("title"),
            "body": {
                "view": {
                    "value": body_value,
                    "representation": "view",
                },
                # v2 returns storage only; keep it under its own name so
                # callers that must not use rendered views can pick it.
                "storage": {
                    "value": body_value,
                    "representation": "storage",
                },
            },
            "version": v2_response.get("version", {}),
            "_links": v2_response.get("_links", {}),
            "created": v2_response.get("version", {}).get("createdAt", ""),
            "updated": v2_response.get("version", {}).get("createdAt", ""),
        }

        # Map v2 author to v1 format
        if author := v2_response.get("author"):
            v1_compatible["author"] = author

        # Map parentCommentId for model compatibility
        if parent_id := v2_response.get("parentCommentId"):
            v1_compatible["parentCommentId"] = parent_id

        # v2 footer-comments endpoint always returns footer comments
        v1_compatible["extensions"] = {"location": "footer"}

        return v1_compatible

    def move_page(
        self,
        page_id: str,
        position: str = "append",
        target_id: str | None = None,
    ) -> None:
        """Move a page using the v1 REST API.

        Uses PUT /wiki/rest/api/content/{id}/move/{position}/{targetId}
        which works with OAuth authentication (unlike movepage.action).

        Args:
            page_id: The ID of the page to move.
            position: Position relative to target. Valid values:
                - "append": Move as child of target (default).
                - "above" or "before": Move before target as sibling.
                - "below" or "after": Move after target as sibling.
            target_id: Target page ID. Required for "append", "before",
                and "after" positions.

        Raises:
            ValueError: If the position is unknown or the move fails.
            HTTPError: If the API request fails (propagates 401/403).
        """
        api_position = _MOVE_POSITIONS.get(position)
        if api_position is None:
            raise ValueError(f"Invalid move position: {position!r}")
        url = (
            f"{self.base_url}/rest/api/content/{path_segment(page_id)}"
            f"/move/{api_position}"
        )
        if target_id:
            url = f"{url}/{path_segment(target_id)}"
        try:
            response = self.session.put(url)
            response.raise_for_status()

            logger.debug(
                f"Successfully moved page '{page_id}' "
                f"(position={position}, target={target_id})"
            )

        except HTTPError as e:
            if e.response is not None and e.response.status_code in [401, 403]:
                raise
            logger.error(f"HTTP error moving page '{page_id}': {e}")
            if e.response is not None:
                logger.error(f"Response: {e.response.text}")
            raise ValueError(f"Failed to move page '{page_id}': {e}") from e
        except Exception as e:
            logger.error(f"Error moving page '{page_id}': {e}")
            raise ValueError(f"Failed to move page '{page_id}': {e}") from e

    def get_page_emoji(self, page_id: str) -> str | None:
        """Get the page title emoji from content properties using v2 API.

        The page emoji (icon shown in navigation) is stored as a content property
        with key 'emoji-title-published' or 'emoji-title-draft'.

        Args:
            page_id: The ID of the page

        Returns:
            The emoji character if set, None otherwise
        """
        try:
            # Use v2 content properties API
            url = f"{self.base_url}/api/v2/pages/{path_segment(page_id)}/properties"

            response = self.session.get(url)
            response.raise_for_status()

            data = response.json()
            properties = data.get("results", [])

            # Look for emoji-title-published first, then emoji-title-draft
            for prop in properties:
                key = prop.get("key", "")
                if key in ("emoji-title-published", "emoji-title-draft"):
                    value = prop.get("value", {})
                    return extract_emoji_from_property(value)

            return None

        except Exception as e:
            if isinstance(e, HTTPError) and e.response is not None:
                logger.debug(
                    f"HTTP error getting emoji for page '{page_id}': {e}\n"
                    f"Response: {e.response.text}"
                )
            else:
                logger.debug(f"Error getting emoji for page '{page_id}': {e}")
            return None

    def _set_page_property(
        self, page_id: str, property_key: str, value: str | None
    ) -> bool:
        """Set or remove a single page property.

        Args:
            page_id: The ID of the page
            property_key: The property key to set
            value: The value to set, or None to delete the property

        Returns:
            True if the operation succeeded, False otherwise
        """
        try:
            if value is None:
                # Delete the property
                url = f"{self.base_url}/api/v2/pages/{path_segment(page_id)}/properties/{path_segment(property_key)}"
                response = self.session.delete(url)
                # 204 No Content or 404 Not Found are both success cases
                return response.status_code in [200, 204, 404]

            # Check if the property already exists
            existing_property = self._get_property(page_id, property_key)

            if existing_property:
                # Update existing property
                url = f"{self.base_url}/api/v2/pages/{path_segment(page_id)}/properties/{path_segment(property_key)}"
                current_version = existing_property.get("version", {}).get("number", 1)
                data = {
                    "key": property_key,
                    "value": value,
                    "version": {"number": current_version + 1},
                }
                response = self.session.put(url, json=data)
            else:
                # Create new property
                url = f"{self.base_url}/api/v2/pages/{path_segment(page_id)}/properties"
                data = {
                    "key": property_key,
                    "value": value,
                }
                response = self.session.post(url, json=data)

            response.raise_for_status()
            return True

        except Exception as e:
            if isinstance(e, HTTPError) and e.response is not None:
                logger.debug(
                    f"HTTP error setting property '{property_key}' for page "
                    f"'{page_id}': {e}\nResponse: {e.response.text}"
                )
            else:
                logger.debug(
                    f"Error setting property '{property_key}' for page '{page_id}': {e}"
                )
            return False

    def set_page_emoji(self, page_id: str, emoji: str | None) -> bool:
        """Set or remove the page title emoji using v2 API.

        The page emoji (icon shown in navigation) is stored as content properties.
        Both 'emoji-title-published' and 'emoji-title-draft' are set to ensure
        the emoji appears in both view and edit modes.

        Args:
            page_id: The ID of the page
            emoji: The emoji character to set, or None to remove the emoji

        Returns:
            True if the operation succeeded, False otherwise
        """
        try:
            # Convert emoji to hex code, or None to delete
            emoji_value = emoji_to_hex_id(emoji) if emoji else None

            # Set both published and draft properties
            published_ok = self._set_page_property(
                page_id, "emoji-title-published", emoji_value
            )
            draft_ok = self._set_page_property(
                page_id, "emoji-title-draft", emoji_value
            )

            if not published_ok:
                logger.warning(
                    f"Failed to set emoji-title-published for page '{page_id}'"
                )
            if not draft_ok:
                logger.warning(f"Failed to set emoji-title-draft for page '{page_id}'")

            return published_ok and draft_ok

        except Exception as e:
            logger.warning(f"Error setting emoji for page '{page_id}': {e}")
            return False

    def _get_property(self, page_id: str, property_key: str) -> dict[str, Any] | None:
        """Get a specific content property by key.

        Args:
            page_id: The ID of the page
            property_key: The property key to retrieve

        Returns:
            The property data if found, None otherwise
        """
        try:
            url = f"{self.base_url}/api/v2/pages/{path_segment(page_id)}/properties/{path_segment(property_key)}"
            response = self.session.get(url)
            if response.status_code == 404:
                return None
            response.raise_for_status()
            return response.json()
        except Exception:
            return None

    def get_page_versions_list(self, page_id: str) -> list[dict[str, Any]]:
        """Get list of all versions for a page using v2 API.

        Args:
            page_id: The ID of page

        Returns:
            List of version objects with their IDs and numbers

        Raises:
            ValueError: If page retrieval fails
        """
        try:
            # Use to versions API endpoint to list all versions
            url = f"{self.base_url}/api/v2/pages/{path_segment(page_id)}/versions"

            response = self.session.get(url)
            response.raise_for_status()

            data = response.json()
            versions = data.get("results", [])
            logger.debug(f"Retrieved {len(versions)} versions for page '{page_id}'")

            return versions

        except Exception as e:
            if isinstance(e, HTTPError) and e.response is not None:
                logger.error(
                    f"HTTP error getting versions list for page '{page_id}': {e}\n"
                    f"Response: {e.response.text}"
                )
            else:
                logger.error(f"Error getting versions list for page '{page_id}': {e}")
            raise ValueError(
                f"Failed to get versions list for page '{page_id}': {e}"
            ) from e

    def get_page_by_version(
        self,
        page_id: str,
        version: int,
        expand: str | None = None,
    ) -> dict[str, Any]:
        """Get a specific version of a page using the v2 API.

        ``GET /pages/{id}?version={n}`` returns the page as it was at that
        version, body included, in the ordinary page shape. The versions
        listing cannot be used for this: its entries carry a ``number`` but
        no id, and ``/versions/{n}`` returns version metadata without a body.

        Args:
            page_id: The ID of page
            version: The version number to retrieve
            expand: Fields to expand in the response

        Returns:
            The page data for the specified version in v1-compatible format

        Raises:
            ValueError: If page retrieval fails or version not found
        """
        try:
            url = f"{self.base_url}/api/v2/pages/{path_segment(page_id)}"
            params: dict[str, Any] = {"body-format": "storage", "version": version}

            response = self.session.get(url, params=params)
            response.raise_for_status()

            v2_response = response.json()
            returned = (v2_response.get("version") or {}).get("number")
            if returned is not None and int(returned) != int(version):
                raise ValueError(f"Version {version} not found for page '{page_id}'")
            logger.debug(f"Successfully retrieved page '{page_id}' version {version}")

            # Get space key from space ID if present
            space_id = v2_response.get("spaceId")
            space_key = self._get_space_key_from_id(space_id) if space_id else "unknown"

            # Convert v2 response to v1-compatible format
            v1_compatible = self._convert_v2_to_v1_format(v2_response, space_key)

            # Add body.storage structure if body content exists
            if "body" in v2_response and v2_response["body"].get("storage"):
                storage_value = v2_response["body"]["storage"].get("value", "")
                v1_compatible["body"] = {
                    "storage": {"value": storage_value, "representation": "storage"}
                }

            # Add version information from version response
            # In versions API, version info is at the top level
            if "number" in v2_response:
                version_data: dict[str, Any] = {
                    "number": v2_response.get("number"),
                }
                if created_at := v2_response.get("createdAt"):
                    version_data["when"] = created_at
                if message := v2_response.get("message"):
                    version_data["message"] = message
                if author := self._user_ref_from_account_id(
                    v2_response.get("authorId")
                ):
                    version_data["by"] = author
                v1_compatible["version"] = version_data
            elif "version" in v2_response and "number" in v2_response["version"]:
                v1_compatible["version"] = self._convert_v2_to_v1_format(
                    v2_response, space_key
                )["version"]

            # Add space information
            if space_id:
                v1_compatible["space"] = {
                    "key": space_key,
                    "id": space_id,
                }

            # Add children.attachment for compatibility with v1 expand
            if "children" in v2_response and "attachment" in v2_response["children"]:
                v1_compatible.setdefault("children", {})["attachment"] = v2_response[
                    "children"
                ]["attachment"]

            return v1_compatible

        except Exception as e:
            if isinstance(e, HTTPError) and e.response is not None:
                logger.error(
                    f"HTTP error getting page '{page_id}' version {version}: {e}\n"
                    f"Response: {e.response.text}"
                )
            else:
                logger.error(f"Error getting page '{page_id}' version {version}: {e}")
            raise ValueError(
                f"Failed to get page '{page_id}' version {version}: {e}"
            ) from e

    def get_page_views(self, page_id: str) -> dict[str, Any]:
        """Get view statistics for a page using the Analytics API.

        Note: This API is only available for Confluence Cloud.

        Args:
            page_id: The ID of the page

        Returns:
            Dictionary containing view statistics:
            - count: Total view count
            - lastSeen: Last viewed timestamp (if available)

        Raises:
            HTTPError: If the API request fails (propagates 401/403)
            ValueError: If page not found or other errors
        """
        try:
            # Use the Analytics API endpoint
            url = f"{self.base_url}/rest/api/analytics/content/{path_segment(page_id)}/views"

            response = self.session.get(url)
            response.raise_for_status()

            data = response.json()
            logger.debug(f"Successfully retrieved view stats for page '{page_id}'")

            return data

        except HTTPError as e:
            # Propagate auth errors (401, 403)
            if e.response is not None and e.response.status_code in [401, 403]:
                logger.error(
                    f"Authentication error getting views for page '{page_id}': {e}"
                )
                raise
            logger.warning(f"HTTP error getting views for page '{page_id}': {e}")
            raise ValueError(
                f"Failed to get view statistics for page '{page_id}': {e}"
            ) from e
        except Exception as e:
            logger.error(f"Error getting views for page '{page_id}': {e}")
            raise ValueError(
                f"Failed to get view statistics for page '{page_id}': {e}"
            ) from e

    def get_page_attachments(
        self,
        page_id: str,
        start: int = 0,
        limit: int = 50,
        filename: str | None = None,
        media_type: str | None = None,
        sort: str | None = None,
    ) -> dict[str, Any]:
        """Get attachments for a page using v2 API.

        Args:
            page_id: The page ID
            start: Starting index for pagination (default: 0)
            limit: Maximum number of results (default: 50, max: 250)
            filename: Filter by filename
            media_type: Filter by media type (e.g., "image/png")
            sort: Sort field (e.g., "created-date", "-created-date")

        Returns:
            Dictionary containing:
            - results: List of attachment objects
            - _links: Pagination links

        Raises:
            HTTPError: If the API request fails (propagates 401/403)
            ValueError: If page not found or other errors
        """
        try:
            url = f"{self.base_url}/api/v2/pages/{path_segment(page_id)}/attachments"
            params: dict[str, Any] = {"start": start, "limit": limit}

            if filename:
                params["filename"] = filename
            if media_type:
                params["media-type"] = media_type
            if sort:
                params["sort"] = sort

            response = self.session.get(url, params=params)
            response.raise_for_status()

            data = response.json()
            logger.debug(
                f"Successfully retrieved attachments for page '{page_id}' "
                f"(found {len(data.get('results', []))})"
            )

            # Convert v2 format to v1-compatible format for consistency
            return self._convert_attachments_v2_to_v1(data)

        except HTTPError as e:
            if e.response is not None and e.response.status_code in [401, 403]:
                logger.error(
                    f"Authentication error getting attachments for page '{page_id}': {e}"
                )
                raise
            logger.warning(f"HTTP error getting attachments for page '{page_id}': {e}")
            raise ValueError(
                f"Failed to get attachments for page '{page_id}': {e}"
            ) from e
        except Exception as e:
            logger.error(f"Error getting attachments for page '{page_id}': {e}")
            raise ValueError(
                f"Failed to get attachments for page '{page_id}': {e}"
            ) from e

    def get_attachment_by_id(self, attachment_id: str) -> dict[str, Any]:
        """Get a single attachment by ID using v2 API.

        Args:
            attachment_id: The attachment ID

        Returns:
            Attachment object in v1-compatible format

        Raises:
            HTTPError: If the API request fails (propagates 401/403)
            ValueError: If attachment not found or other errors
        """
        try:
            url = f"{self.base_url}/api/v2/attachments/{path_segment(attachment_id)}"

            response = self.session.get(url)
            response.raise_for_status()

            data = response.json()
            logger.debug(f"Successfully retrieved attachment '{attachment_id}'")

            # Convert v2 format to v1-compatible format
            return self._convert_single_attachment_v2_to_v1(data)

        except HTTPError as e:
            if e.response is not None and e.response.status_code in [401, 403]:
                logger.error(
                    f"Authentication error getting attachment '{attachment_id}': {e}"
                )
                raise
            if e.response is not None and e.response.status_code == 404:
                raise ValueError(f"Attachment '{attachment_id}' not found") from e
            logger.warning(f"HTTP error getting attachment '{attachment_id}': {e}")
            raise ValueError(f"Failed to get attachment '{attachment_id}': {e}") from e
        except Exception as e:
            logger.error(f"Error getting attachment '{attachment_id}': {e}")
            raise ValueError(f"Failed to get attachment '{attachment_id}': {e}") from e

    def delete_attachment(self, attachment_id: str) -> None:
        """Delete an attachment by ID using v2 API.

        Args:
            attachment_id: The attachment ID to delete

        Raises:
            HTTPError: If the API request fails (propagates 401/403)
            ValueError: If attachment not found or deletion fails
        """
        try:
            url = f"{self.base_url}/api/v2/attachments/{path_segment(attachment_id)}"

            response = self.session.delete(url)
            response.raise_for_status()

            logger.info(f"Successfully deleted attachment '{attachment_id}'")

        except HTTPError as e:
            if e.response is not None and e.response.status_code in [401, 403]:
                logger.error(
                    f"Authentication error deleting attachment '{attachment_id}': {e}"
                )
                raise
            if e.response is not None and e.response.status_code == 404:
                raise ValueError(f"Attachment '{attachment_id}' not found") from e
            logger.warning(f"HTTP error deleting attachment '{attachment_id}': {e}")
            raise ValueError(
                f"Failed to delete attachment '{attachment_id}': {e}"
            ) from e
        except Exception as e:
            logger.error(f"Error deleting attachment '{attachment_id}': {e}")
            raise ValueError(
                f"Failed to delete attachment '{attachment_id}': {e}"
            ) from e

    def _convert_attachments_v2_to_v1(
        self, v2_response: dict[str, Any]
    ) -> dict[str, Any]:
        """Convert v2 attachments list response to v1-compatible format.

        Args:
            v2_response: The v2 API response with results array

        Returns:
            Response formatted like v1 API for compatibility
        """
        results = v2_response.get("results", [])
        converted_results = [
            self._convert_single_attachment_v2_to_v1(att) for att in results
        ]

        return {
            "results": converted_results,
            "start": v2_response.get("start", 0),
            "limit": v2_response.get("limit", 50),
            "size": len(converted_results),
            "_links": v2_response.get("_links", {}),
        }

    def _convert_single_attachment_v2_to_v1(
        self, v2_attachment: dict[str, Any]
    ) -> dict[str, Any]:
        """Convert a single v2 attachment to v1-compatible format.

        Args:
            v2_attachment: Single attachment object from v2 API

        Returns:
            Attachment formatted like v1 API for compatibility
        """
        return {
            "id": v2_attachment.get("id"),
            "type": "attachment",
            "status": v2_attachment.get("status", "current"),
            "title": v2_attachment.get("title"),
            "metadata": {
                "mediaType": v2_attachment.get("mediaType"),
                "comment": v2_attachment.get("comment"),
            },
            "extensions": {
                "fileSize": v2_attachment.get("fileSize"),
                "mediaType": v2_attachment.get("mediaType"),
            },
            "version": v2_attachment.get("version", {}),
            "_links": v2_attachment.get("_links", {}),
        }
