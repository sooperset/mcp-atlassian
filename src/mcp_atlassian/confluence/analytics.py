"""Analytics mixin for Confluence page view statistics.

This module provides functionality to retrieve page view statistics
from Confluence Cloud using the Analytics API.

Note: The Analytics API is only available for Confluence Cloud.
Server/Data Center instances do not support this API.
"""

import logging
from datetime import datetime

from requests.exceptions import HTTPError

from ..models.confluence.analytics import PageViews, PageViewsBatchResponse
from ..utils.urls import path_segment
from .client import ConfluenceClient

logger = logging.getLogger("mcp-atlassian")


class AnalyticsMixin(ConfluenceClient):
    """Confluence Cloud page view analytics."""

    def get_page_views(
        self,
        page_id: str,
        include_title: bool = True,
    ) -> PageViews:
        """Get view statistics for a Confluence page.

        Note: This API is only available for Confluence Cloud.

        Args:
            page_id: The ID of the page
            include_title: Whether to fetch and include the page title

        Returns:
            PageViews with view statistics

        Raises:
            ValueError: If analytics is unavailable or the response lacks a count
            HTTPError: If the analytics request fails
        """
        adapter = self._v2_adapter
        if adapter is None:
            raise ValueError(
                "Page view analytics is only available for Confluence Cloud. "
                "Server/Data Center instances do not support the Analytics API."
            )

        # Get page title if requested
        page_title = None
        if include_title:
            try:
                page_info = adapter.get_page(page_id, expand="title")
                page_title = page_info.get("title")
            except Exception as e:
                logger.warning(f"Could not fetch title for page {page_id}: {e}")

        views_data = self._get_page_views_direct(page_id)
        if not isinstance(views_data, dict) or "count" not in views_data:
            raise ValueError(f"Missing view count for page {page_id}")

        # Parse last viewed timestamp if available
        last_viewed = None
        last_seen_str = views_data.get("lastSeen")
        if last_seen_str:
            try:
                # Try parsing ISO format timestamp
                last_viewed = datetime.fromisoformat(
                    last_seen_str.replace("Z", "+00:00")
                )
            except (ValueError, AttributeError):
                pass

        return PageViews(
            page_id=page_id,
            page_title=page_title,
            total_views=views_data["count"],
            last_viewed=last_viewed,
        )

    def _get_page_views_direct(
        self,
        page_id: str,
    ) -> dict:
        """Get page views using direct API call.

        Args:
            page_id: The ID of the page

        Returns:
            Dictionary with view statistics

        Raises:
            HTTPError: If the API request fails
        """
        url = (
            f"{self._v1_rest_base_url()}/rest/api/analytics/content/"
            f"{path_segment(page_id)}/views"
        )
        response = self.confluence._session.get(url)
        response.raise_for_status()
        return response.json()

    def batch_get_page_views(
        self,
        page_ids: list[str],
        include_title: bool = True,
    ) -> PageViewsBatchResponse:
        """Get view statistics for multiple pages.

        Args:
            page_ids: List of page IDs
            include_title: Whether to fetch and include page titles

        Returns:
            PageViewsBatchResponse with results for all pages
        """
        pages: list[PageViews] = []
        errors: list[dict[str, str]] = []

        for page_id in page_ids:
            try:
                page_views = self.get_page_views(page_id, include_title=include_title)
                pages.append(page_views)
            except HTTPError as e:
                # Propagate auth errors
                if e.response is not None and e.response.status_code in [401, 403]:
                    raise
                errors.append({"page_id": page_id, "error": str(e)})
            except Exception as e:
                errors.append({"page_id": page_id, "error": str(e)})

        return PageViewsBatchResponse(
            pages=pages,
            total_count=len(page_ids),
            success_count=len(pages),
            error_count=len(errors),
            errors=errors,
        )
