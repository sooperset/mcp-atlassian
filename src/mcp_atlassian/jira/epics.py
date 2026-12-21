"""Module for Jira epic operations."""

import logging
from collections import Counter
from typing import Any

from ..exceptions import MCPAtlassianAuthenticationError
from ..models.jira import JiraIssue, JiraSearchResult
from ..utils.pagination import clamp_limit
from ..utils.urls import path_segment
from .client import JiraClient
from .protocols import (
    FieldsOperationsProto,
    IssueOperationsProto,
    SearchOperationsProto,
    UsersOperationsProto,
)
from .utils import quote_jql_string_literal

logger = logging.getLogger("mcp-jira")

# Hard ceiling on children aggregated by get_epic_summary. Enforced in the
# library (not just the MCP parameter) so a direct call cannot fan out
# unbounded; clamp_limit() is a no-op unless separately configured.
_MAX_EPIC_SUMMARY_CHILDREN = 500


class EpicsMixin(
    JiraClient,
    FieldsOperationsProto,
    IssueOperationsProto,
    SearchOperationsProto,
    UsersOperationsProto,
):
    """Mixin for Jira epic operations."""

    def _try_discover_fields_from_existing_epic(
        self, field_ids: dict[str, str]
    ) -> None:
        """
        Try to discover Epic fields from existing epics in the Jira instance.

        This is a fallback method used when standard field discovery doesn't find
        all the necessary Epic-related fields. It searches for an existing Epic and
        analyzes its field structure to identify Epic fields dynamically.

        Args:
            field_ids: Dictionary of field IDs to update with discovered fields
        """
        try:
            # If we already have both epic fields, no need to search
            if all(field in field_ids for field in ["epic_name", "epic_link"]):
                return

            # Find an Epic in the system
            epics_jql = "issuetype = Epic ORDER BY created DESC"
            results = self.jira.jql(epics_jql, fields="*all", limit=1)
            if not isinstance(results, dict):
                msg = f"Unexpected return value type from `jira.jql`: {type(results)}"
                logger.error(msg)
                raise TypeError(msg)

            # If no epics found, we can't use this method
            if not results or not results.get("issues"):
                logger.warning("No existing Epics found to analyze field structure")
                return

            # Get the most recent Epic
            epic = results["issues"][0]
            fields = epic.get("fields", {})
            logger.debug(f"Found existing Epic {epic.get('key')} to analyze")

            # Look for Epic Name and other Epic fields
            for field_id, value in fields.items():
                if not field_id.startswith("customfield_"):
                    continue

                # Analyze the field value to determine what it might be
                if isinstance(value, str) and field_id not in field_ids.values():
                    # Epic Name is typically a string value
                    if "epic_name" not in field_ids and 3 <= len(value) <= 255:
                        field_ids["epic_name"] = field_id
                        logger.debug(
                            f"Discovered possible Epic Name field from existing Epic: {field_id}"
                        )

                # Look for color-related values (typically a string like "green", "blue", etc.)
                elif isinstance(value, str) and value.lower() in [
                    "green",
                    "blue",
                    "red",
                    "yellow",
                    "orange",
                    "purple",
                ]:
                    if "epic_color" not in field_ids:
                        field_ids["epic_color"] = field_id
                        logger.debug(
                            f"Discovered possible Epic Color field from existing Epic: {field_id}"
                        )
                # Look for fields that might be used for Epic Link
                elif value is not None and "epic_link" not in field_ids:
                    # Epic Link typically references another issue key or ID
                    try:
                        # Sometimes the value itself is a string containing a key
                        if isinstance(value, str) and "-" in value and len(value) < 20:
                            field_ids["epic_link"] = field_id
                            logger.debug(
                                f"Discovered possible Epic Link field from existing Epic: {field_id}"
                            )
                    except Exception as e:
                        logger.debug(
                            f"Error analyzing potential Epic Link field: {str(e)}"
                        )

            logger.debug(
                f"Updated field IDs after analyzing existing Epic: {field_ids}"
            )

        except Exception as e:
            logger.error(f"Error discovering fields from existing Epic: {str(e)}")

    def prepare_epic_fields(
        self,
        fields: dict[str, Any],
        summary: str,
        kwargs: dict[str, Any],
        project_key: str | None = None,
    ) -> None:
        """
        Prepare epic-specific fields for issue creation.

        Args:
            fields: The fields dictionary to update
            summary: The issue summary that can be used as a default epic name
            kwargs: Additional fields from the user
            project_key: Optional project key for checking field requirements
        """
        try:
            # Get all field IDs
            field_ids = self.get_field_ids_to_epic()
            logger.info(f"Discovered Jira field IDs for Epic creation: {field_ids}")

            # Get required fields for Epic issue type if project_key provided
            required_fields = {}
            if project_key:
                try:
                    epic_type_id = self._find_epic_issue_type_id(project_key)
                    required_fields = self.get_required_fields(
                        epic_type_id or "Epic", project_key
                    )
                    logger.debug(
                        f"Required fields for Epic in project {project_key}: {list(required_fields.keys())}"
                    )
                except Exception as e:
                    logger.warning(f"Could not check field requirements: {e}")

            # Extract and handle epic_name
            epic_name_field = self._get_epic_name_field_id(field_ids)
            if epic_name_field:
                # Get epic name value
                epic_name = kwargs.pop(
                    "epic_name", kwargs.pop("epicName", summary)
                )  # Use summary as default if epic_name not provided

                # Check if this field is required
                if epic_name_field in required_fields:
                    # Add to fields for initial creation
                    fields[epic_name_field] = epic_name
                    logger.info(
                        f"Adding required Epic Name ({epic_name_field}: {epic_name}) to creation fields"
                    )
                else:
                    # Store for post-creation update as before
                    kwargs["__epic_name_field"] = epic_name_field
                    kwargs["__epic_name_value"] = epic_name
                    logger.info(
                        f"Storing optional Epic Name ({epic_name_field}: {epic_name}) for post-creation update"
                    )

            # Extract and handle epic_color
            epic_color_field = self._get_epic_color_field_id(field_ids)
            if epic_color_field:
                epic_color = (
                    kwargs.pop("epic_color", None)
                    or kwargs.pop("epicColor", None)
                    or kwargs.pop("epic_colour", None)
                    or "green"  # Default color
                )

                # Check if this field is required
                if epic_color_field in required_fields:
                    # Add to fields for initial creation
                    fields[epic_color_field] = epic_color
                    logger.info(
                        f"Adding required Epic Color ({epic_color_field}: {epic_color}) to creation fields"
                    )
                else:
                    # Store for post-creation update
                    kwargs["__epic_color_field"] = epic_color_field
                    kwargs["__epic_color_value"] = epic_color
                    logger.info(
                        f"Storing optional Epic Color ({epic_color_field}: {epic_color}) for post-creation update"
                    )

            # Handle any other epic-related fields
            for key, value in list(kwargs.items()):
                if key.startswith("epic_") and key in field_ids:
                    field_key = key.replace("epic_", "")
                    field_id = field_ids[key]

                    # Check if this field is required
                    if field_id in required_fields:
                        # Add to fields for initial creation
                        fields[field_id] = value
                        logger.info(
                            f"Adding required Epic field ({field_id} from {key}: {value}) to creation fields"
                        )
                    else:
                        # Store for post-creation update
                        kwargs[f"__epic_{field_key}_field"] = field_id
                        kwargs[f"__epic_{field_key}_value"] = value
                        logger.info(
                            f"Storing optional Epic field ({field_id} from {key}: {value}) for post-creation update"
                        )
                    kwargs.pop(key)  # Remove from kwargs to avoid duplicate processing

            # Warn if epic_name field is required but wasn't discovered
            if not epic_name_field:
                logger.warning(
                    "Could not find Epic Name field ID. Epic creation may fail. "
                    "Consider setting it explicitly in your kwargs."
                )

        except Exception as e:
            logger.error(f"Error preparing Epic-specific fields: {str(e)}")

    def _get_epic_name_field_id(self, field_ids: dict[str, str]) -> str | None:
        """
        Get the field ID for Epic Name, using multiple strategies.

        Args:
            field_ids: Dictionary of field IDs

        Returns:
            The field ID for Epic Name if found, None otherwise
        """
        # Strategy 1: Check if already discovered by get_field_ids_to_epic
        if "epic_name" in field_ids:
            return field_ids["epic_name"]
        if "Epic Name" in field_ids:
            return field_ids["Epic Name"]

        # Strategy 2: Check common field IDs used across different Jira instances
        common_ids = ["customfield_10011", "customfield_10005", "customfield_10004"]
        for field_id in common_ids:
            if field_id in field_ids.values():
                logger.debug(f"Using common Epic Name field ID: {field_id}")
                return field_id

        # Strategy 3: Try to find by dynamic name pattern in available fields
        for key, value in field_ids.items():
            if (
                "epic" in key.lower() and "name" in key.lower()
            ) or "epicname" in key.lower():
                logger.debug(f"Found potential Epic Name field by pattern: {value}")
                return value

        logger.debug("Could not determine Epic Name field ID")
        return None

    def _get_epic_color_field_id(self, field_ids: dict[str, str]) -> str | None:
        """
        Get the field ID for Epic Color, using multiple strategies.

        Args:
            field_ids: Dictionary of field IDs

        Returns:
            The field ID for Epic Color if found, None otherwise
        """
        # Strategy 1: Check if already discovered by get_field_ids_to_epic
        if "epic_color" in field_ids:
            return field_ids["epic_color"]
        if "epic_colour" in field_ids:
            return field_ids["epic_colour"]

        # Strategy 2: Check common field IDs
        common_ids = ["customfield_10012", "customfield_10013"]
        for field_id in common_ids:
            if field_id in field_ids.values():
                logger.debug(f"Using common Epic Color field ID: {field_id}")
                return field_id

        # Strategy 3: Find by dynamic name pattern
        for key, value in field_ids.items():
            if "epic" in key.lower() and (
                "color" in key.lower() or "colour" in key.lower()
            ):
                logger.debug(f"Found potential Epic Color field by pattern: {value}")
                return value

        logger.debug("Could not determine Epic Color field ID")
        return None

    def _is_epic_issue(self, issue: dict[str, Any]) -> bool:
        """Return whether project metadata identifies an issue as an Epic."""
        fields = issue.get("fields", {})
        if not isinstance(fields, dict):
            return False

        issue_type = fields.get("issuetype", {})
        if not isinstance(issue_type, dict):
            return False

        project = fields.get("project", {})
        project_key = project.get("key") if isinstance(project, dict) else None
        issue_type_id = issue_type.get("id")
        if isinstance(project_key, str) and project_key and issue_type_id is not None:
            epic_type_id = self._find_epic_issue_type_id(project_key)
            if epic_type_id is not None:
                return str(issue_type_id) == epic_type_id

        issue_type_name = issue_type.get("name", "")
        return isinstance(issue_type_name, str) and self._is_epic_issue_type(
            issue_type_name
        )

    def link_issue_to_epic(self, issue_key: str, epic_key: str) -> JiraIssue:
        """
        Link an existing issue to an epic.

        Args:
            issue_key: The key of the issue to link (e.g. 'PROJ-123')
            epic_key: The key of the epic to link to (e.g. 'PROJ-456')

        Returns:
            JiraIssue: The updated issue

        Raises:
            ValueError: If the epic_key is not an actual epic
            Exception: If there is an error linking the issue to the epic
        """
        try:
            # Verify that both issue and epic exist
            issue = self.jira.get_issue(path_segment(issue_key))
            epic = self.jira.get_issue(path_segment(epic_key))
            if not isinstance(issue, dict):
                msg = (
                    f"Unexpected return value type from `jira.get_issue`: {type(issue)}"
                )
                logger.error(msg)
                raise TypeError(msg)
            if not isinstance(epic, dict):
                msg = (
                    f"Unexpected return value type from `jira.get_issue`: {type(epic)}"
                )
                logger.error(msg)
                raise TypeError(msg)

            # Check if the epic key corresponds to an actual epic
            if not self._is_epic_issue(epic):
                error_msg = f"Error linking issue to epic: {epic_key} is not an Epic"
                raise ValueError(error_msg)

            # Get the dynamic field IDs for this Jira instance
            field_ids = self.get_field_ids_to_epic()

            # Try the parent field first (if discovered or natively supported)
            try:
                fields = {"parent": {"key": epic_key}}
                self.jira.update_issue(
                    issue_key=path_segment(issue_key), update={"fields": fields}
                )
                if self._verify_epic_link(issue_key, epic_key, "parent"):
                    logger.info(
                        f"Successfully linked {issue_key} to {epic_key} using parent field"
                    )
                    return self.get_issue(issue_key)
                logger.info(
                    f"Parent field update did not persist epic {epic_key} "
                    f"on {issue_key}. Trying discovered fields..."
                )
            except Exception as e:
                logger.info(
                    f"Couldn't link using parent field: {str(e)}. Trying discovered fields..."
                )

            # Try using the discovered Epic Link field
            if "epic_link" in field_ids:
                discovered_field = field_ids["epic_link"]
                try:
                    epic_link_fields: dict[str, str] = {discovered_field: epic_key}
                    self.jira.update_issue(
                        issue_key=path_segment(issue_key),
                        update={"fields": epic_link_fields},
                    )
                    if self._verify_epic_link(issue_key, epic_key, discovered_field):
                        logger.info(
                            f"Successfully linked {issue_key} to {epic_key} "
                            f"using discovered epic_link field: {discovered_field}"
                        )
                        return self.get_issue(issue_key)
                    logger.info(
                        f"Discovered epic_link field {discovered_field} did not "
                        f"persist epic {epic_key} on {issue_key}. "
                        "Trying fallback methods..."
                    )
                except Exception as e:
                    logger.info(
                        f"Couldn't link using discovered epic_link field: {str(e)}. Trying fallback methods..."
                    )

            # Fallback to common custom fields if dynamic discovery didn't work
            custom_field_attempts: list[dict[str, str]] = [
                {"customfield_10014": epic_key},  # Common in Jira Cloud
                {"customfield_10008": epic_key},  # Common in Jira Server
                {"customfield_10000": epic_key},  # Also common
                {"customfield_11703": epic_key},  # Known from previous error
                {"epic_link": epic_key},  # Sometimes used
            ]

            for attempt_fields in custom_field_attempts:
                try:
                    self.jira.update_issue(
                        issue_key=path_segment(issue_key),
                        update={"fields": attempt_fields},
                    )
                    field_id = list(attempt_fields.keys())[0]
                    if self._verify_epic_link(issue_key, epic_key, field_id):
                        logger.info(
                            f"Successfully linked {issue_key} to {epic_key} "
                            f"using field: {field_id}"
                        )

                        # Verified to persist — cache the working field ID
                        if self._field_ids_cache is None:
                            self._field_ids_cache = []
                        self._field_ids_cache.append(
                            {"id": field_id, "name": "epic_link"}
                        )
                        return self.get_issue(issue_key)
                    logger.info(
                        f"Field {field_id} update was accepted but epic "
                        f"{epic_key} did not persist on {issue_key}"
                    )
                except Exception as e:
                    logger.info(
                        f"Couldn't link using fields {attempt_fields}: {str(e)}"
                    )
                    continue

            # Method 2: Try to use direct issue linking (relates to, etc.)
            try:
                logger.info(
                    f"Attempting to create issue link between {issue_key} and {epic_key}"
                )
                link_data = {
                    "type": {"name": "Relates to"},
                    "inwardIssue": {"key": issue_key},
                    "outwardIssue": {"key": epic_key},
                }
                self.jira.create_issue_link(link_data)
                if self._verify_epic_link(issue_key, epic_key):
                    logger.info(
                        f"Created relationship link between {issue_key} and {epic_key}"
                    )
                    return self.get_issue(issue_key)
                logger.info(
                    "Issue link call returned without raising, but link between "
                    f"{issue_key} and {epic_key} was not persisted"
                )
            except Exception as link_error:
                logger.error(f"Error creating issue link: {str(link_error)}")

            # If we get here, none of our attempts worked
            raise ValueError(
                f"Could not link issue {issue_key} to epic {epic_key}. Your Jira instance might use a different field for epic links."
            )

        except ValueError:
            # Re-raise ValueError as is
            raise
        except Exception as e:
            logger.error(f"Error linking {issue_key} to epic {epic_key}: {str(e)}")
            # Ensure exception messages follow the expected format for tests
            if "API error" in str(e):
                raise Exception(f"Error linking issue to epic: {str(e)}")
            raise

    def _verify_epic_link(
        self, issue_key: str, epic_key: str, field_id: str | None = None
    ) -> bool:
        """Re-fetch an issue and verify that the expected epic link persisted."""
        refreshed = self.jira.get_issue(path_segment(issue_key))
        if not isinstance(refreshed, dict):
            return False
        fields = refreshed.get("fields")
        if not isinstance(fields, dict):
            return False

        if field_id == "parent":
            parent = fields.get("parent")
            if isinstance(parent, dict):
                return parent.get("key") == epic_key
            return parent == epic_key

        if field_id is not None:
            value = fields.get(field_id)
            if isinstance(value, dict):
                return value.get("key") == epic_key
            return value == epic_key

        links = fields.get("issuelinks")
        if not isinstance(links, list):
            return False
        for link in links:
            if not isinstance(link, dict):
                continue
            outward = link.get("outwardIssue")
            inward = link.get("inwardIssue")
            if (isinstance(outward, dict) and outward.get("key") == epic_key) or (
                isinstance(inward, dict) and inward.get("key") == epic_key
            ):
                return True
        return False

    def get_epic_issues(
        self, epic_key: str, start: int = 0, limit: int = 50
    ) -> list[JiraIssue]:
        """
        Get all issues linked to a specific epic.

        Thin wrapper over :meth:`_get_epic_issues_result` that preserves the
        historical ``list[JiraIssue]`` contract. Callers that need pagination
        metadata (``total`` / ``next_page_token``) to reason about
        completeness should use :meth:`_get_epic_issues_result` directly.

        Args:
            epic_key: The key of the epic (e.g. 'PROJ-123')
            start: Starting index for pagination
            limit: Maximum number of issues to return

        Returns:
            List of JiraIssue models representing the issues linked to the epic

        Raises:
            ValueError: If the issue is not an Epic
            Exception: If there is an error getting epic issues
        """
        result, _ = self._get_epic_issues_result(epic_key, start=start, limit=limit)
        return result.issues if result is not None else []

    def _get_epic_issues_result(
        self, epic_key: str, start: int = 0, limit: int = 50
    ) -> tuple[JiraSearchResult | None, str | None]:
        """Run the cross-edition child-search chain and return the winner.

        This is the metadata-preserving core behind :meth:`get_epic_issues`.
        It tries each discovery strategy in turn and returns the *first*
        strategy's :class:`JiraSearchResult` that actually matched issues, so
        the caller can inspect ``total`` (Server/DC) or ``next_page_token``
        (Cloud) to tell whether more children exist beyond ``limit``.

        The winning strategy's JQL is returned alongside the result so the
        caller can page *the same query* on Server/DC. Paging must NOT re-run
        the whole chain: an empty later page from the winning query would
        otherwise fall through (see the METHOD 1 empty-result comment) to a
        different strategy and mix unrelated result sets.

        Returns:
            ``(result, jql)`` — the winning ``JiraSearchResult`` (issues
            non-empty) and the JQL that produced it; or ``(None, None)`` when
            every strategy that ran came back empty (a genuinely childless
            epic).

        Raises:
            ValueError: If the issue is not an Epic.
            MCPAtlassianAuthenticationError: If a child search fails auth.
            Exception: If *every* attempted strategy errored (a fetch
                failure, distinct from a childless epic).
        """
        try:
            # First, check if the issue is an Epic
            epic = self.jira.get_issue(path_segment(epic_key))
            if not isinstance(epic, dict):
                msg = (
                    f"Unexpected return value type from `jira.get_issue`: {type(epic)}"
                )
                logger.error(msg)
                raise TypeError(msg)
            fields_data = epic.get("fields", {})

            # Check if the issue is an Epic
            issuetype_data = fields_data.get("issuetype", {})
            issue_type_name = issuetype_data.get("name", "")

            # Quote/escape once: every JQL strategy below splices epic_key
            # into a string literal, so an epic_key containing a `"` or `\`
            # must not be able to break out of it.
            quoted_epic_key = quote_jql_string_literal(epic_key)

            if not self._is_epic_issue(epic):
                # Try to verify via JQL as a fallback
                is_epic = False
                try:
                    verify_jql = f"key = {quoted_epic_key} AND issuetype = Epic"
                    verify_result = self.search_issues(verify_jql, limit=1)
                    if verify_result and len(verify_result.issues) > 0:
                        is_epic = True
                except MCPAtlassianAuthenticationError:
                    # An auth failure here must not be masked as "not an Epic";
                    # propagate it so ErrorPreservingFastMCP can surface it.
                    raise
                except Exception as e:
                    # If JQL fails, stick with our previous determination
                    logger.debug(f"JQL verification failed: {e}")

                if not is_epic:
                    error_msg = (
                        f"Issue {epic_key} is not an Epic, it is a "
                        f"{issue_type_name or 'unknown type'}"
                    )
                    raise ValueError(error_msg)

            # Track which methods we've tried
            tried_methods = set()
            # Distinguish "every search strategy errored" from "the searches
            # ran fine but the epic genuinely has no children": the former is
            # a fetch failure the caller must be able to see, the latter is a
            # legitimate empty result. `had_clean_completion` flips True as
            # soon as any strategy's search returns without raising; if it is
            # still False after every attempt, the chain failed rather than
            # came up empty. `last_error` carries context for that failure.
            had_clean_completion = False
            last_error: Exception | None = None

            # Find the Epic Link field
            field_ids = self.get_field_ids_to_epic()
            epic_link_field = self._find_epic_link_field(field_ids)

            # METHOD 1: Try with 'issueFunction in issuesScopedToEpic' - this works in many Jira instances
            if "issueFunction" not in tried_methods:
                tried_methods.add("issueFunction")
                try:
                    jql = f"issueFunction in issuesScopedToEpic({quoted_epic_key})"
                    logger.info(f"Trying to get epic issues with issueFunction: {jql}")

                    search_result = self.search_issues(jql, start=start, limit=limit)
                    had_clean_completion = True
                    # A JiraSearchResult is always truthy (a populated model),
                    # so gate on its issues: an empty result must fall through
                    # to the parent / Epic Link strategies below rather than
                    # short-circuiting the whole discovery chain with [].
                    if search_result.issues:
                        logger.info(
                            f"Successfully found {len(search_result.issues)} issues for epic {epic_key} using issueFunction"
                        )
                        return search_result, jql
                except MCPAtlassianAuthenticationError:
                    # Auth failures must propagate (see get_epic_summary); never
                    # let them be swallowed as "just another failed strategy".
                    raise
                except Exception as e:
                    # Log exception but continue with fallback
                    last_error = e
                    logger.warning(
                        f"Error searching epic issues with issueFunction: {str(e)}"
                    )

            # METHOD 2: Try using parent relationship - common in many Jira setups
            if "parent" not in tried_methods:
                tried_methods.add("parent")
                try:
                    jql = f"parent = {quoted_epic_key}"
                    logger.info(
                        f"Trying to get epic issues with parent relationship: {jql}"
                    )
                    result = self._get_epic_issues_result_by_jql(
                        epic_key, jql, start, limit
                    )
                    had_clean_completion = True
                    if result.issues:
                        logger.info(
                            f"Successfully found {len(result.issues)} issues for epic {epic_key} using parent relationship"
                        )
                        return result, jql
                except MCPAtlassianAuthenticationError:
                    raise
                except Exception as parent_error:
                    last_error = parent_error
                    logger.warning(
                        f"Error with parent relationship approach: {str(parent_error)}"
                    )

            # METHOD 3: If we found an Epic Link field, try using it
            if epic_link_field and "epicLinkField" not in tried_methods:
                tried_methods.add("epicLinkField")
                try:
                    jql = f'"{epic_link_field}" = {quoted_epic_key}'
                    logger.info(
                        f"Trying to get epic issues with epic link field: {jql}"
                    )
                    result = self._get_epic_issues_result_by_jql(
                        epic_key, jql, start, limit
                    )
                    had_clean_completion = True
                    if result.issues:
                        logger.info(
                            f"Successfully found {len(result.issues)} issues for epic {epic_key} using epic link field {epic_link_field}"
                        )
                        return result, jql
                except MCPAtlassianAuthenticationError:
                    raise
                except Exception as e:
                    last_error = e
                    logger.warning(
                        f"Error using epic link field {epic_link_field}: {str(e)}"
                    )

            # METHOD 4: Try using 'Epic Link' as a textual field name
            if "epicLinkName" not in tried_methods:
                tried_methods.add("epicLinkName")
                try:
                    jql = f'"Epic Link" = {quoted_epic_key}'
                    logger.info(
                        f"Trying to get epic issues with 'Epic Link' field name: {jql}"
                    )
                    result = self._get_epic_issues_result_by_jql(
                        epic_key, jql, start, limit
                    )
                    had_clean_completion = True
                    if result.issues:
                        logger.info(
                            f"Successfully found {len(result.issues)} issues for epic {epic_key} using 'Epic Link' field name"
                        )
                        return result, jql
                except MCPAtlassianAuthenticationError:
                    raise
                except Exception as e:
                    last_error = e
                    logger.warning(f"Error using 'Epic Link' field name: {str(e)}")

            # METHOD 5: Try using issue links with a specific link type
            if "issueLinks" not in tried_methods:
                tried_methods.add("issueLinks")
                try:
                    # Try to find issues linked to this epic with standard link types
                    link_types = ["relates to", "blocks", "is blocked by", "is part of"]
                    for link_type in link_types:
                        jql = f'issueLink = "{link_type}" and issueLink = {quoted_epic_key}'
                        logger.info(
                            f"Trying to get epic issues with issue links: {jql}"
                        )
                        try:
                            result = self._get_epic_issues_result_by_jql(
                                epic_key, jql, start, limit
                            )
                            had_clean_completion = True
                            if result.issues:
                                logger.info(
                                    f"Successfully found {len(result.issues)} issues for epic {epic_key} using issue links with type '{link_type}'"
                                )
                                return result, jql
                        except MCPAtlassianAuthenticationError:
                            raise
                        except Exception as link_type_error:
                            # Just try the next link type
                            last_error = link_type_error
                            continue
                except MCPAtlassianAuthenticationError:
                    raise
                except Exception as e:
                    last_error = e
                    logger.warning(f"Error using issue links approach: {str(e)}")

            # METHOD 6: Last resort - try each common Epic Link field ID directly
            if "commonFields" not in tried_methods:
                tried_methods.add("commonFields")
                common_epic_fields = [
                    "customfield_10014",
                    "customfield_10008",
                    "customfield_10100",
                    "customfield_10001",
                    "customfield_10002",
                    "customfield_10003",
                    "customfield_10004",
                    "customfield_10005",
                    "customfield_10006",
                    "customfield_10007",
                    "customfield_11703",
                ]

                for field_id in common_epic_fields:
                    try:
                        jql = f'"{field_id}" = {quoted_epic_key}'
                        logger.info(
                            f"Trying to get epic issues with common field ID: {jql}"
                        )
                        result = self._get_epic_issues_result_by_jql(
                            epic_key, jql, start, limit
                        )
                        had_clean_completion = True
                        if result.issues:
                            logger.info(
                                f"Successfully found {len(result.issues)} issues for epic {epic_key} using field ID {field_id}"
                            )
                            # Cache this successful field ID for future use
                            if self._field_ids_cache is None:
                                self._field_ids_cache = []
                            self._field_ids_cache.append(
                                {"id": field_id, "name": "epic_link"}
                            )
                            return result, jql
                    except MCPAtlassianAuthenticationError:
                        raise
                    except Exception as field_error:
                        # Just try the next field ID
                        last_error = field_error
                        continue

            # Every attempted strategy erroring is a fetch failure, not an
            # empty epic: surface it so callers (e.g. get_epic_summary) can
            # report partial data rather than an authoritative "0 children".
            # If at least one strategy's search *ran* (returned without
            # raising), we treat an empty overall result as a genuinely
            # childless epic: the strategies are ordered most-reliable-first,
            # so a clean empty search is strong evidence there are no
            # discoverable children. (This is a pragmatic "any clean search
            # ⇒ empty" rule, not a guarantee that every strategy completed.)
            if not had_clean_completion and last_error is not None:
                # No "Error getting epic issues:" prefix here — the top-level
                # handler below adds it when it re-wraps this exception.
                raise Exception(
                    f"all child-search strategies failed for epic "
                    f"{epic_key}: {last_error}"
                ) from last_error

            # Every strategy that ran came back empty: a genuinely childless
            # epic. Signal that with None so the caller can distinguish it
            # from a fetch failure (which raises above).
            logger.warning(
                f"No issues found for epic {epic_key} after trying multiple approaches"
            )
            return None, None

        except ValueError:
            # Re-raise ValueError (like "not an Epic") as is
            raise
        except MCPAtlassianAuthenticationError:
            # Auth failures propagate untouched so ErrorPreservingFastMCP can
            # expose them; never fold them into the generic wrap below.
            raise
        except Exception as e:
            # Wrap other exceptions
            logger.error(f"Error getting issues for epic {epic_key}: {str(e)}")
            raise Exception(f"Error getting epic issues: {str(e)}") from e

    def _fetch_epic_children(
        self, epic_key: str, max_children: int
    ) -> tuple[list[JiraIssue], bool]:
        """Fetch an epic's children plus a real "more exist" signal.

        Delegates to :meth:`_get_epic_issues_result`, which tries several
        strategies (``issuesScopedToEpic``, the ``parent`` field,
        discovered custom fields, the Epic Link name, issue links, and
        common field IDs) so this works across Cloud, Server/Data
        Center, and instances with non-standard epic configurations.

        On Cloud, ``search_issues`` paginates internally, so the first
        call returns up to ``max_children``. On Server/DC each response
        caps at 50, so we page with ``start`` until we have enough or a
        short page signals the end.

        The ``has_more`` flag is derived from the winning strategy's
        server-reported metadata, not from an over-fetch sentinel (which a
        pagination ceiling could clamp away): Cloud uses the v3
        ``next_page_token`` (present iff more results exist beyond what we
        fetched), Server/DC uses the authoritative ``total`` match count.

        Args:
            epic_key: The epic's issue key.
            max_children: Upper bound on the number of children fetched.

        Returns:
            ``(children, has_more)`` — up to ``max_children`` child issues,
            and whether the server reports more children beyond them.
        """
        page_size = 50
        first_limit = (
            max_children if self.config.is_cloud else min(page_size, max_children)
        )
        first_result, winning_jql = self._get_epic_issues_result(
            epic_key, start=0, limit=first_limit
        )
        if first_result is None or winning_jql is None:
            # Genuinely childless epic (every strategy ran and matched none).
            # The two are returned together, so this also narrows winning_jql
            # to a non-None str for the Server/DC paging below.
            return [], False
        first_page = first_result.issues

        if self.config.is_cloud:
            children = first_page[:max_children]
            # Cloud v3 search returns next_page_token iff more results exist
            # beyond the page we fetched — the server's own boundary signal.
            has_more = first_result.next_page_token is not None or (
                len(first_page) > max_children
            )
            return children, has_more

        # Server/DC: page with an explicit row offset (not the deduped count,
        # which would drift and re-request overlapping windows). Dedupe by
        # key so unstable JQL ordering across pages can't double-count a
        # child. Keep paging only while the previous page came back full — a
        # short page means we've reached the end.
        unique: dict[str, JiraIssue] = {}
        for issue in first_page:
            if issue.key and issue.key not in unique:
                unique[issue.key] = issue

        # `total` is the authoritative match count for the winning JQL
        # (Server/DC populates it; -1 means "unknown").
        total = first_result.total

        offset = len(first_page)
        last_page_size = len(first_page)
        last_request = first_limit
        while last_page_size >= last_request and len(unique) < max_children:
            remaining = max_children - len(unique)
            last_request = min(page_size, remaining)
            # Page the SAME winning JQL — not the full chain. Re-running the
            # chain would (per the METHOD 1 empty-result fall-through) switch
            # to a different strategy on an empty later page, mixing unrelated
            # result sets under a `total` that describes only the first query.
            page_result = self._get_epic_issues_result_by_jql(
                epic_key, winning_jql, offset, last_request
            )
            page = page_result.issues
            last_page_size = len(page)
            if not page:
                break
            offset += len(page)
            for issue in page:
                if issue.key and issue.key not in unique:
                    unique[issue.key] = issue

        children = list(unique.values())[:max_children]
        if total >= 0:
            # Authoritative: more exist iff the query matched more than we
            # collected. This makes "exactly max_children children" correctly
            # complete (total == collected), not a false "maybe more".
            has_more = total > len(children)
        else:
            # No total reported: fall back to "we filled the cap and the last
            # page was still full", i.e. the stream did not visibly end.
            has_more = len(children) >= max_children and last_page_size >= last_request
        return children, has_more

    def get_epic_summary(
        self, epic_key: str, *, max_children: int = 100, include_children: bool = False
    ) -> dict[str, Any]:
        """Aggregate an epic's children by status, assignee, and type.

        Designed to back the ``epic_summary`` section of
        ``jira_get_issue``. The caller is expected to have already
        confirmed ``epic_key`` refers to an Epic (via
        :meth:`_is_epic_issue_type`); this method does not re-fetch the
        epic itself.

        Fetching children turns a single-issue read into a fan-out, so
        the result is bounded and never overstates completeness:

        * ``truncated`` is ``True`` when the server reports more children
          than we aggregated. The signal is the winning search's own
          ``has_more`` (Cloud ``next_page_token`` / Server-DC ``total``),
          so an epic with *exactly* ``max_children`` children is not a
          false positive.
        * ``partial`` and ``truncated`` are ``True`` (with
          ``completion_percentage`` left ``None``) whenever the server
          reports children beyond the fetched boundary. The ``reason`` says
          which lever the caller has: ``"fetch_failed"`` (the children could
          not be fetched), ``"truncated"`` (more children than
          ``max_children`` — raise ``max_children`` to see more), or
          ``"pagination_ceiling"`` (the configured
          ``ATLASSIAN_MAX_PAGINATION_LIMIT`` capped the fetch; a
          server-operator setting the caller cannot override). A completion
          percentage is only reported when every child was counted.
        * ``completion_percentage`` is derived from the stable ``done``
          status *category*, not localized status names.
        * assignees are aggregated by account id where available, with
          an explicit ``unassigned`` bucket; ``assignee_names`` maps ids
          back to display names for readability.

        Args:
            epic_key: The epic's issue key.
            max_children: Upper bound on children to aggregate (1-500;
                values above the hard cap are clamped).
            include_children: When ``True``, add a compact ``children``
                list (key, status, assignee) — never full issue objects.

        Returns:
            A dict with ``total_children``, ``by_status``,
            ``by_assignee`` (+ ``assignee_names``), ``by_type``,
            ``completion_percentage``, ``partial``, and ``truncated``;
            plus ``children`` when requested.
        """
        # Enforce the hard cap in the library itself: clamp_limit() is a
        # no-op unless configured, so a direct call must not be able to
        # fan out unbounded above the documented ceiling.
        max_children = clamp_limit(max_children, context="jira.get_epic_summary")
        max_children = max(1, min(max_children, _MAX_EPIC_SUMMARY_CHILDREN))

        try:
            children, has_more = self._fetch_epic_children(epic_key, max_children)
        except MCPAtlassianAuthenticationError:
            # An auth failure is not a "partial summary" — re-raise it so
            # ErrorPreservingFastMCP can surface it to the caller. Only
            # operational child-fetch failures become reason: "fetch_failed".
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning(f"Could not fetch children for epic {epic_key}: {e}")
            return {
                "total_children": None,
                "by_status": {},
                "by_assignee": {},
                "assignee_names": {},
                "by_type": {},
                "completion_percentage": None,
                "partial": True,
                "reason": "fetch_failed",
                "truncated": False,
            }

        # `has_more` is the server's real "children exist beyond what we
        # aggregated" signal (Cloud next_page_token / Server-DC total), so an
        # epic with exactly max_children children is complete, not a false
        # positive. When it *is* set, distinguish which limit was binding:
        #   * ATLASSIAN_MAX_PAGINATION_LIMIT (a server-operator ceiling the
        #     caller cannot raise) — reason "pagination_ceiling"; vs
        #   * max_children (the caller's own cap — raise it to see more) —
        #     reason "truncated".
        # max_children is already clamped above, so the ceiling is the binding
        # limit whenever clamp_limit() would pull a larger request back down
        # to it (i.e. an active ceiling at or below max_children).
        pagination_ceiling_limited = has_more and (
            clamp_limit(max_children + 1, context="jira.get_epic_summary")
            <= max_children
        )
        # A configured pagination ceiling is still a truncation boundary. The
        # reason distinguishes it from the caller's own max_children cap, but
        # the response must not imply that all children were aggregated.
        truncated = has_more

        by_status: Counter[str] = Counter()
        by_assignee: Counter[str] = Counter()
        by_type: Counter[str] = Counter()
        assignee_names: dict[str, str] = {}
        done_count = 0
        children_output: list[dict[str, Any]] = []

        for child in children:
            status_name = child.status.name if child.status else "Unknown"
            if (
                child.status
                and child.status.category
                and child.status.category.key == "done"
            ):
                done_count += 1
            by_status[status_name] += 1

            assignee_name = (
                child.assignee.display_name.strip() if child.assignee else ""
            )
            if child.assignee and child.assignee.account_id:
                assignee_key = child.assignee.account_id
            elif assignee_name and assignee_name.casefold() != "unassigned":
                # Server/DC issues have no account id; fall back to name.
                assignee_key = assignee_name
            else:
                # Empty assignee objects can still be returned by Jira for an
                # unassigned issue; keep the bucket stable across editions.
                assignee_key = "unassigned"
            if child.assignee and assignee_key != "unassigned":
                assignee_names[assignee_key] = assignee_name
            by_assignee[assignee_key] += 1

            type_name = child.issue_type.name if child.issue_type else "Unknown"
            by_type[type_name] += 1

            if include_children:
                children_output.append(
                    {
                        "key": child.key,
                        "status": status_name,
                        "assignee": (
                            child.assignee.display_name
                            if child.assignee
                            else "Unassigned"
                        ),
                    }
                )

        total = len(children)
        # Both caller and operator pagination caps are incomplete data, so
        # withhold the completion percentage whenever the result is truncated.
        partial = truncated
        completion: float | None
        if partial:
            completion = None
        else:
            completion = round(done_count / total * 100, 1) if total else 0.0

        result: dict[str, Any] = {
            "total_children": total,
            "by_status": dict(by_status),
            "by_assignee": dict(by_assignee),
            "assignee_names": assignee_names,
            "by_type": dict(by_type),
            "completion_percentage": completion,
            "partial": partial,
            "truncated": truncated,
        }
        # A caller can page past `truncated` by raising max_children, but
        # cannot page past `pagination_ceiling` (a server-operator setting);
        # keep the reasons distinct so the caller knows which lever exists.
        if pagination_ceiling_limited:
            result["reason"] = "pagination_ceiling"
        elif truncated:
            result["reason"] = "truncated"
        if include_children:
            result["children"] = children_output
        return result

    def _find_epic_link_field(self, field_ids: dict[str, str]) -> str | None:
        """
        Find the Epic Link field with fallback mechanisms.

        Args:
            field_ids: Dictionary of field IDs

        Returns:
            The field ID for Epic Link if found, None otherwise
        """
        # First try the standard field name with case-insensitive matching
        for name in ["epic_link", "epiclink", "Epic Link", "epic link", "EPIC LINK"]:
            if name in field_ids:
                logger.info(
                    f"Found Epic Link field by name: {name} -> {field_ids[name]}"
                )
                return field_ids[name]

        # Next, look for any field ID that contains "epic" and "link"
        # (case-insensitive) in the name
        for field_name, field_id in field_ids.items():
            if (
                isinstance(field_name, str)
                and "epic" in field_name.lower()
                and "link" in field_name.lower()
            ):
                logger.info(
                    f"Found potential Epic Link field: {field_name} -> {field_id}"
                )
                return field_id

        # Look for any customfield that might be an epic link
        # Common epic link field IDs across different Jira instances
        known_epic_fields = [
            "customfield_10014",  # Common in Jira Cloud
            "customfield_10008",  # Common in Jira Server
            "customfield_10100",
            "customfield_10001",
            "customfield_10002",
            "customfield_10003",
            "customfield_10004",
            "customfield_10005",
            "customfield_10006",
            "customfield_10007",
            "customfield_11703",  # Added based on error message
        ]

        # Check if any of these known fields exist in our field IDs values
        for field_id in known_epic_fields:
            if field_id in field_ids.values():
                logger.info(f"Using known epic link field ID: {field_id}")
                return field_id

        # Try with common system names for epic link field
        system_names = ["system.epic-link", "com.pyxis.greenhopper.jira:gh-epic-link"]
        for name in system_names:
            if name in field_ids:
                logger.info(
                    f"Found Epic Link field by system name: {name} -> {field_ids[name]}"
                )
                return field_ids[name]

        # If we still can't find it, try to detect it from issue links
        try:
            # Try to find an existing epic
            epics = self._find_sample_epic()
            if epics:
                epic_key = epics[0].get("key")
                if not isinstance(epic_key, str):
                    msg = f"Unexpected return value type from `_find_sample_epic`: {type(epic_key)}"
                    logger.error(msg)
                    raise TypeError(msg)

                # Try to find issues linked to this epic
                issues = self._find_issues_linked_to_epic(epic_key)
                for issue in issues:
                    # Check fields for any that contain the epic key
                    fields = issue.get("fields", {})
                    for field_id, value in fields.items():
                        if (
                            field_id.startswith("customfield_")
                            and isinstance(value, str)
                            and value == epic_key
                        ):
                            logger.info(
                                f"Detected epic link field {field_id} from linked issue"
                            )
                            return field_id
        except Exception as e:
            logger.warning(f"Error detecting epic link field from issues: {str(e)}")

        # As a last resort, look for any customfield that starts with customfield_
        # and has "epic" in its schema name or description
        try:
            all_fields = self.jira.get_all_fields()
            if not isinstance(all_fields, list):
                msg = f"Unexpected return value type from `jira.get_all_fields`: {type(all_fields)}"
                logger.error(msg)
                raise TypeError(msg)

            for field in all_fields:
                field_id = field.get("id", "")
                schema = field.get("schema", {})
                custom_type = schema.get("custom", "")
                if field_id.startswith("customfield_") and (
                    "epic" in custom_type.lower()
                    or "epic" in field.get("name", "").lower()
                    or "epic" in field.get("description", "").lower()
                ):
                    logger.info(
                        f"Found potential Epic Link field by schema inspection: {field_id}"
                    )
                    return field_id
        except Exception as e:
            logger.warning(
                f"Error during schema inspection for Epic Link field: {str(e)}"
            )

        # No Epic Link field found
        logger.warning("Could not determine Epic Link field with any method")
        return None

    def _find_sample_epic(self) -> list[dict]:
        """
        Find a sample epic to use for detecting the epic link field.

        Returns:
            List of epics found
        """
        try:
            # Search for issues with type=Epic
            jql = "issuetype = Epic ORDER BY updated DESC"
            response = self.jira.jql(jql, limit=1)
            if not isinstance(response, dict):
                msg = f"Unexpected return value type from `jira.jql`: {type(response)}"
                logger.error(msg)
                raise TypeError(msg)

            if response and "issues" in response and response["issues"]:
                return response["issues"]
        except Exception as e:
            logger.warning(f"Error finding sample epic: {str(e)}")
        return []

    def _find_issues_linked_to_epic(self, epic_key: str) -> list[dict]:
        """
        Find issues linked to a specific epic.

        Args:
            epic_key: The key of the epic

        Returns:
            List of issues found
        """
        try:
            # Try several JQL formats to find linked issues. epic_key is
            # spliced unquoted here, so it must still be quoted/escaped to
            # stay inside its own literal rather than the surrounding one.
            quoted_epic_key = quote_jql_string_literal(epic_key)
            for query in [
                f"'Epic Link' = {quoted_epic_key}",
                f"'Epic' = {quoted_epic_key}",
                f"parent = {quoted_epic_key}",
                f"issueFunction in issuesScopedToEpic({quoted_epic_key})",
            ]:
                try:
                    response = self.jira.jql(query, limit=5)
                    if not isinstance(response, dict):
                        msg = f"Unexpected return value type from `jira.jql`: {type(response)}"
                        logger.error(msg)
                        raise TypeError(msg)
                    if response.get("issues"):
                        return response["issues"]
                except Exception:
                    # Try next query format
                    continue
        except Exception as e:
            logger.warning(f"Error finding issues linked to epic {epic_key}: {str(e)}")
        return []

    def _get_epic_issues_result_by_jql(
        self, epic_key: str, jql: str, start: int, limit: int
    ) -> JiraSearchResult:
        """Run a JQL child search and return the full result.

        Preserves the ``JiraSearchResult`` (``total`` / ``next_page_token``)
        so the caller can reason about completeness, unlike
        :meth:`_get_epic_issues_by_jql`, which unwraps to a bare list.

        Args:
            epic_key: The key of the epic
            jql: JQL query to execute
            start: Starting index for pagination
            limit: Maximum number of issues to return

        Returns:
            The ``JiraSearchResult`` for the query.
        """
        search_result = self.search_issues(jql, start=start, limit=limit)
        if not search_result.issues:
            logger.warning(f"No issues found for epic {epic_key} with query: {jql}")
        return search_result

    def _get_epic_issues_by_jql(
        self, epic_key: str, jql: str, start: int, limit: int
    ) -> list[JiraIssue]:
        """
        Helper method to get issues using a JQL query.

        Args:
            epic_key: The key of the epic
            jql: JQL query to execute
            start: Starting index for pagination
            limit: Maximum number of issues to return

        Returns:
            List of JiraIssue models
        """
        return self._get_epic_issues_result_by_jql(epic_key, jql, start, limit).issues

    def update_epic_fields(self, issue_key: str, kwargs: dict[str, Any]) -> JiraIssue:
        """
        Update Epic-specific fields after Epic creation.

        This method implements the second step of the two-step Epic creation process,
        applying Epic-specific fields that may be rejected during initial creation
        due to screen configuration restrictions.

        Args:
            issue_key: The key of the created Epic
            kwargs: Dictionary containing special keys with Epic field information

        Returns:
            JiraIssue: The updated Epic

        Raises:
            Exception: If there is an error updating the Epic fields
        """
        try:
            # Extract Epic fields from kwargs
            update_fields = {}

            # Process Epic Name field
            if "__epic_name_field" in kwargs and "__epic_name_value" in kwargs:
                epic_name_field = kwargs.pop("__epic_name_field")
                epic_name_value = kwargs.pop("__epic_name_value")
                update_fields[epic_name_field] = epic_name_value
                logger.info(
                    f"Updating Epic Name field ({epic_name_field}): {epic_name_value}"
                )

            # Process Epic Color field
            if "__epic_color_field" in kwargs and "__epic_color_value" in kwargs:
                epic_color_field = kwargs.pop("__epic_color_field")
                epic_color_value = kwargs.pop("__epic_color_value")
                update_fields[epic_color_field] = epic_color_value
                logger.info(
                    f"Updating Epic Color field ({epic_color_field}): {epic_color_value}"
                )

            # Process any other stored Epic fields
            epic_field_keys = [
                k for k in kwargs if k.startswith("__epic_") and k.endswith("_field")
            ]
            for field_key in epic_field_keys:
                # Get corresponding value key
                value_key = field_key.replace("_field", "_value")
                if value_key in kwargs:
                    field_id = kwargs.pop(field_key)
                    field_value = kwargs.pop(value_key)
                    update_fields[field_id] = field_value
                    logger.info(f"Updating Epic field ({field_id}): {field_value}")

            # If we have fields to update, make the API call
            if update_fields:
                logger.info(f"Updating Epic {issue_key} with fields: {update_fields}")
                try:
                    # First try using the generic update_issue method
                    self.jira.update_issue(
                        path_segment(issue_key), update={"fields": update_fields}
                    )
                    logger.info(
                        f"Successfully updated Epic {issue_key} with Epic-specific fields"
                    )
                except Exception as update_error:
                    # Log the error but don't raise yet - try alternative approaches
                    logger.warning(
                        f"Error updating Epic with primary method: {str(update_error)}"
                    )

                    # Try updating fields one by one as fallback
                    success = False
                    for field_id, field_value in update_fields.items():
                        try:
                            self.jira.update_issue(
                                path_segment(issue_key),
                                update={"fields": {field_id: field_value}},
                            )
                            logger.info(
                                f"Successfully updated Epic field {field_id} with value {field_value}"
                            )
                            success = True
                        except Exception as field_error:
                            logger.warning(
                                f"Failed to update Epic field {field_id}: {str(field_error)}"
                            )

                    # If even individual updates failed, log but continue
                    if not success:
                        logger.error(
                            f"Failed to update Epic {issue_key} with Epic-specific fields. "
                            f"The Epic was created but may be missing required attributes."
                        )

            # Return the updated Epic
            return self.get_issue(issue_key)

        except Exception as e:
            logger.error(f"Error in update_epic_fields: {str(e)}")
            # Return the Epic even if the update failed
            return self.get_issue(issue_key)
