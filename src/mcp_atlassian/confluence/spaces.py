"""Module for Confluence space operations."""

import logging
from typing import cast

import requests

from .client import ConfluenceClient
from .scope import allowed_space_keys
from .v2_adapter import ConfluenceV2Adapter

logger = logging.getLogger("mcp-atlassian")


class SpacesMixin(ConfluenceClient):
    """Mixin for Confluence space operations."""

    @property
    def _v2_adapter(self) -> ConfluenceV2Adapter | None:
        """Get the v2 API adapter for Cloud OAuth.

        Confluence Cloud has removed the v1 space listing from the OAuth
        gateway (410 Gone), so spaces are listed through v2 there.

        Returns:
            ConfluenceV2Adapter instance if OAuth is configured on Cloud,
            None otherwise.
        """
        if self.config.auth_type == "oauth" and self.config.is_cloud:
            return ConfluenceV2Adapter(
                session=self.confluence._session, base_url=self.confluence.url
            )
        return None

    def get_spaces(self, start: int = 0, limit: int = 10) -> dict[str, object]:
        """
        Get all available spaces.

        Args:
            start: The starting index for pagination
            limit: Maximum number of spaces to return

        Returns:
            Dictionary containing space information with results and metadata

        Raises:
            ValueError: If the API response is malformed while a spaces filter is set
        """
        v2_adapter = self._v2_adapter
        if v2_adapter:
            spaces = v2_adapter.get_spaces(start, limit)
        else:
            spaces = self.confluence.get_all_spaces(start=start, limit=limit)

        spaces_result = cast(dict[str, object], spaces)
        allowed_spaces = allowed_space_keys(self.config)
        if allowed_spaces is None:
            return spaces_result

        results = (
            spaces_result.get("results") if isinstance(spaces_result, dict) else None
        )
        if not isinstance(results, list):
            raise ValueError(
                "Confluence get spaces returned a malformed response where "
                "'results' is not a list"
            )

        filtered_results = [
            space
            for space in results
            if isinstance(space, dict)
            and isinstance(space.get("key"), str)
            and space["key"].strip().upper() in allowed_spaces
        ]
        filtered_response = dict(spaces_result)
        filtered_response["results"] = filtered_results
        if "size" in filtered_response:
            filtered_response["size"] = len(filtered_results)
        return filtered_response

    def get_user_contributed_spaces(self, limit: int = 250) -> dict:
        """
        Get spaces the current user has contributed to.

        Args:
            limit: Maximum number of results to return

        Returns:
            Dictionary of space keys to space information
        """
        try:
            allowed_spaces = allowed_space_keys(self.config)

            # Use CQL to find content the user has contributed to
            cql = "contributor = currentUser() order by lastmodified DESC"
            results = self.confluence.cql(cql=cql, limit=limit)

            # Extract and deduplicate spaces
            spaces = {}
            for result in results.get("results", []):
                space_key = None
                space_name = None

                # Try to extract space from container
                if "resultGlobalContainer" in result:
                    container = result.get("resultGlobalContainer", {})
                    space_name = container.get("title")
                    display_url = container.get("displayUrl", "")
                    if display_url and "/spaces/" in display_url:
                        space_key = display_url.split("/spaces/")[1].split("/")[0]

                # Try to extract from content expandable
                if (
                    not space_key
                    and "content" in result
                    and "_expandable" in result["content"]
                ):
                    expandable = result["content"].get("_expandable", {})
                    space_path = expandable.get("space", "")
                    if space_path and space_path.startswith("/rest/api/space/"):
                        space_key = space_path.split("/rest/api/space/")[1]

                # Try to extract from URL
                if not space_key and "url" in result:
                    url = result.get("url", "")
                    if url and url.startswith("/spaces/"):
                        space_key = url.split("/spaces/")[1].split("/")[0]

                if (
                    space_key
                    and (
                        allowed_spaces is None
                        or space_key.strip().upper() in allowed_spaces
                    )
                    and space_key not in spaces
                ):
                    # Add some defaults if we couldn't extract all fields
                    space_name = space_name or f"Space {space_key}"
                    spaces[space_key] = {"key": space_key, "name": space_name}

            return spaces

        except KeyError as e:
            logger.error(f"Missing key in Confluence spaces data: {str(e)}")
            return {}
        except ValueError as e:
            logger.error(f"Invalid value in Confluence spaces: {str(e)}")
            return {}
        except TypeError as e:
            logger.error(f"Type error when processing Confluence spaces: {str(e)}")
            return {}
        except requests.RequestException as e:
            logger.error(f"Network error when fetching spaces: {str(e)}")
            return {}
        except Exception as e:  # noqa: BLE001 - Intentional fallback with logging
            logger.error(f"Unexpected error fetching Confluence spaces: {str(e)}")
            logger.debug("Full exception details for Confluence spaces:", exc_info=True)
            return {}
