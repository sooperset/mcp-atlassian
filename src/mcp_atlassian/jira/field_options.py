"""Module for Jira custom field options operations."""

import logging
from collections.abc import Iterator
from typing import Any

from ..models.jira.field_option import FieldContext, FieldOption
from ..utils.urls import path_segment
from .client import MAX_PAGED_REQUESTS, JiraClient

logger = logging.getLogger("mcp-jira")

# Hard stop on pagination loops that otherwise trust a remote-reported
# total/count to know when to stop — a misbehaving or malicious server could
# otherwise keep a loop (and its growing result list) running indefinitely.
MAX_PAGINATION_PAGES = 50


class FieldOptionsMixin(JiraClient):
    """Mixin for Jira custom field options operations.

    Provides methods to discover available options for custom fields
    (select, multi-select, radio, checkbox, cascading select).

    Cloud uses the Field Configuration Context API.
    Server/DC falls back to createmeta allowedValues.
    """

    def _field_values(self, url: str) -> Iterator[dict[str, Any]]:
        """Read Cloud context and option pages, even when Jira caps maxResults."""
        start = 0
        for _ in range(MAX_PAGED_REQUESTS):
            page = self.jira.get(url, params={"startAt": start, "maxResults": 100})
            if not isinstance(page, dict) or not isinstance(page.get("values"), list):
                raise ValueError("Invalid custom field page")
            values = page["values"]
            yield from (value for value in values if isinstance(value, dict))
            start += len(values)
            if not values or page.get("isLast") is True:
                return
            total = page.get("total")
            if isinstance(total, int) and start >= total:
                return
            if total is None and "isLast" not in page:
                return
        raise ValueError("Custom field pagination exceeded the page limit")

    def get_field_contexts(self, field_id: str) -> list[FieldContext]:
        """Get contexts for a custom field.

        Contexts define which projects/issue types a field applies to.
        Cloud only — Server/DC does not support this endpoint.

        Args:
            field_id: The custom field ID (e.g., 'customfield_10001')

        Returns:
            List of FieldContext objects (empty on Server/DC)
        """
        if not self.config.is_cloud:
            return []

        url = f"rest/api/3/field/{path_segment(field_id)}/context"
        try:
            return [
                FieldContext.from_api_response(ctx) for ctx in self._field_values(url)
            ]
        except Exception as e:
            logger.error(f"Error getting field contexts for {field_id}: {e}")
            return []

    def get_field_options(
        self,
        field_id: str,
        context_id: str | None = None,
        project_key: str | None = None,
        issue_type: str | None = None,
    ) -> list[FieldOption]:
        """Get allowed option values for a custom field.

        Cloud: Uses the Field Context Option API with pagination.
            If context_id is not provided, auto-resolves by fetching
            contexts and using the global context.
        Server/DC: Uses createmeta to get allowedValues.
            Requires project_key and issue_type parameters.

        Args:
            field_id: The custom field ID (e.g., 'customfield_10001')
            context_id: Context ID (Cloud only, auto-resolved if None)
            project_key: Project key (required for Server/DC)
            issue_type: Issue type name (required for Server/DC)

        Returns:
            List of FieldOption objects

        Raises:
            ValueError: If Server/DC and project_key/issue_type missing
        """
        if self.config.is_cloud:
            return self._get_field_options_cloud(field_id, context_id)
        else:
            return self._get_field_options_server(field_id, project_key, issue_type)

    def _get_field_options_cloud(
        self, field_id: str, context_id: str | None
    ) -> list[FieldOption]:
        """Get field options via Cloud API with pagination.

        Args:
            field_id: The custom field ID
            context_id: Context ID (auto-resolved if None)

        Returns:
            List of FieldOption objects
        """
        # Auto-resolve context if not provided
        if context_id is None:
            contexts = self.get_field_contexts(field_id)
            if not contexts:
                logger.warning(
                    f"No contexts found for field {field_id}. "
                    "Cannot retrieve options without a context."
                )
                return []

            # Prefer global context
            global_ctx = next((c for c in contexts if c.is_global_context), None)
            context_id = global_ctx.id if global_ctx else contexts[0].id

        # Paginate through all options
        entries: list[tuple[FieldOption, str | None]] = []
        start_at = 0
        max_results = 100
        pages = 0

        while True:
            if pages >= MAX_PAGINATION_PAGES:
                logger.warning(
                    f"Stopping option pagination for field {field_id} context "
                    f"{context_id} at {MAX_PAGINATION_PAGES} pages"
                )
                break
            pages += 1
            try:
                response = self.jira.get(
                    f"rest/api/3/field/{path_segment(field_id)}"
                    f"/context/{path_segment(context_id)}/option",
                    params={"startAt": start_at, "maxResults": max_results},
                )

                if not isinstance(response, dict):
                    break

                values = response.get("values", [])
                for item in values:
                    if isinstance(item, dict):
                        parent = item.get("optionId")
                        option = FieldOption.from_api_response(item)
                        entries.append(
                            (option, str(parent) if parent is not None else None)
                        )

                total = response.get("total", len(values))
                start_at += len(values)

                if start_at >= total or not values:
                    break

            except Exception as e:
                logger.error(
                    f"Error getting options for {field_id} context {context_id}: {e}"
                )
                break

        # A child can precede its parent or arrive on a different page.
        roots = {opt.id: opt for opt, ref in entries if ref is None and opt.id}
        options = []
        for option, ref in entries:
            if ref is not None and ref in roots:
                roots[ref].child_options.append(option)
            else:
                # Preserve unmatched rows if pagination stopped early.
                options.append(option)
        return options

    def _get_field_options_server(
        self,
        field_id: str,
        project_key: str | None,
        issue_type: str | None,
    ) -> list[FieldOption]:
        """Get field options via Server/DC createmeta.

        Uses the new createmeta endpoint introduced in Jira 9.x+:
        ``/rest/api/2/issue/createmeta/{project}/issuetypes/{issueTypeId}``

        Args:
            field_id: The custom field ID
            project_key: Project key (required)
            issue_type: Issue type name (required)

        Returns:
            List of FieldOption objects

        Raises:
            ValueError: If project_key or issue_type is missing
        """
        if not project_key or not issue_type:
            msg = (
                "Server/DC requires project_key and issue_type "
                "parameters to retrieve field options. "
                "Example: get_field_options('customfield_10001', "
                "project_key='PROJ', issue_type='Bug')"
            )
            raise ValueError(msg)

        try:
            # Step 1: Resolve issue type name to ID
            if not hasattr(self, "get_project_issue_types"):
                logger.error(
                    "get_project_issue_types not available. "
                    "Cannot resolve issue type ID."
                )
                return []

            all_issue_types = self.get_project_issue_types(project_key)
            issue_type_id = None
            for it in all_issue_types:
                if it.get("name", "").lower() == issue_type.lower():
                    issue_type_id = it.get("id")
                    break

            if not issue_type_id:
                logger.warning(
                    f"Issue type '{issue_type}' not found in project '{project_key}'"
                )
                return []

            # Step 2: Paginate through createmeta fields
            start_at = 0
            max_results = 50
            pages = 0

            while True:
                if pages >= MAX_PAGINATION_PAGES:
                    logger.warning(
                        f"Stopping createmeta pagination for field {field_id} "
                        f"in {project_key}/{issue_type} at "
                        f"{MAX_PAGINATION_PAGES} pages"
                    )
                    break
                pages += 1
                meta = self.jira.issue_createmeta_fieldtypes(
                    project=path_segment(project_key),
                    issue_type_id=path_segment(issue_type_id),
                    start=start_at,
                    limit=max_results,
                )

                if not isinstance(meta, dict):
                    return []

                field_entries = meta.get("values", [])
                for entry in field_entries:
                    if isinstance(entry, dict) and entry.get("fieldId") == field_id:
                        allowed_values = entry.get("allowedValues", [])
                        return [
                            FieldOption.from_api_response(item)
                            for item in allowed_values
                            if isinstance(item, dict)
                        ]

                total = meta.get("total", len(field_entries))
                start_at += len(field_entries)
                if start_at >= total or not field_entries:
                    break

            return []

        except ValueError:
            raise
        except Exception as e:
            logger.error(f"Error getting options for {field_id} via createmeta: {e}")
            return []
