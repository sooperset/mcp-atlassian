"""Module for Jira comment operations.

Internal-only guard (JIRA_INTERNAL_ONLY_PROJECTS) coverage map:

- Guarded routes: add_comment (here), add_comment_with_media (here),
  edit_comment (here), delete_comment (here), transition_issue's comment
  argument (transitions.py), and create_issue_link's comment payload
  (links.py).
- Known non-covered route: add_worklog's comment (worklog.py) is left
  unguarded by design — worklog entries are not portal-visible to JSM
  customers by default, so a worklog comment does not carry the
  customer-visible-leak risk this guard exists for.
- Attachments are not covered: uploading them (attachments.py) and deleting
  them through update_issue's delete_attachments change no comment text, and
  the guard does not look at them.
- Audited non-routes: FormattingMixin.add_comment_to_transition_data has
  no production caller (the transition path uses
  TransitionsMixin._add_comment_to_transition_data, whose caller is
  guarded), and update_issue never emits an update.comment block.
- Scope: the setting names whole *projects*, but the customer-visibility
  risk it exists for is per *issue* — only a JSM customer request has a
  portal view. add_comment therefore exempts issues in a guarded project
  that are not requests (see _is_servicedesk_request), because the
  ServiceDesk comment API they would need does not exist for them. The same
  classification lets an explicit ``public`` on any project fall back to an
  ordinary comment only when the issue is definitely not a request.
- Non-request is not "no audience": Jira stores an ordinary comment as
  customer-visible (jsdPublic true), and it shows on the portal if the issue
  later gets a request type. So ``public=False`` on a non-request posts the
  ordinary comment with the ``sd.public.comment`` internal property. In a
  guarded project an omitted ``public`` does too, and ``public=True`` is
  refused there as it is on a request.
"""

import logging
import re
from typing import Any, cast

from requests.exceptions import HTTPError

from ..models.jira.adf import build_media_comment_adf, merge_adf_with_preserved_media
from ..models.jira.comment import adf_comment_body, parse_comment_visibility
from ..utils import parse_date
from ..utils.io import open_confined, validate_safe_path
from ..utils.media import ATTACHMENT_MAX_BYTES, get_image_dimensions
from ..utils.urls import path_segment
from .client import JiraClient
from .config import normalize_project_key
from .protocols import AttachmentMediaOperationsProto
from .scope import allowed_project_keys

logger = logging.getLogger("mcp-jira")

_CANONICAL_ISSUE_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*-\d+$")

# The comment property JSM reads to mark a comment internal. Accepted on
# create by the platform comment API, v2 and v3 alike.
_INTERNAL_NOTE_PROPERTY = {"key": "sd.public.comment", "value": {"internal": True}}

# Markdown image syntax used to position an inline attachment inside a comment
# body: ``![alt](media:0)`` (index into the media list) or ``![alt](shot.png)``
# (matching a media entry's filename), with an optional title. Fenced and inline
# code are matched first, without a target, so placeholders in code stay text.
# The lengths are bounded so that unclosed image syntax cannot slow the scan.
_MEDIA_PLACEHOLDER_RE = re.compile(
    r"^```.*?(?:^```|\Z)"
    r"|(?<!`)(?P<ticks>`+)(?!`)[^\n]*?(?<!`)(?P=ticks)(?!`)"
    r"|!\[[^\]]{0,1000}\]\(\s{0,20}(?P<target>[^)\s]{1,255})"
    r"(?:\s{1,20}\"[^\"\n]{0,1000}\")?\s{0,20}\)",
    re.MULTILINE | re.DOTALL,
)


class _CommentWrittenError(Exception):
    """Jira stored the comment, but its response could not be read."""


def _http_status(exc: BaseException) -> int | None:
    """Extract the HTTP status code from an exception, if it carries one.

    Preferred over matching on ``str(exc)``: an HTTPError raised for a
    response with an empty body stringifies to ``""``, so a substring test
    silently misses the status it is looking for.

    Args:
        exc: The exception to inspect.

    Returns:
        The HTTP status code, or None if the exception does not carry one.
    """
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status if isinstance(status, int) else None


class CommentsMixin(JiraClient):
    """Mixin for Jira comment operations."""

    @staticmethod
    def _is_canonical_issue_key(issue_key: str) -> bool:
        """Return whether an issue key is already in canonical form.

        Canonical means normalization would not change it, it carries no
        whitespace, and it matches ``PROJECT-123``. A 404 from the request
        probe is only evidence about the spelling that was probed, so only a
        canonical key may be classified as "not a customer request".

        Args:
            issue_key: The caller-provided Jira issue key.

        Returns:
            True if the key is canonical.
        """
        normalized = normalize_project_key(issue_key)
        project, separator, suffix = normalized.partition("-")
        canonical = (
            f"{normalize_project_key(project)}-{normalize_project_key(suffix)}"
            if separator
            else normalized
        )
        return (
            issue_key == canonical
            and not any(char.isspace() for char in canonical)
            and _CANONICAL_ISSUE_KEY_RE.fullmatch(canonical) is not None
        )

    @classmethod
    def _require_canonical_guarded_issue_key(cls, issue_key: str) -> str:
        """Reject ambiguous issue keys before relaxing an internal-only guard.

        The guard deliberately normalizes project keys so padded or invisible
        input cannot evade protection. The request probe and the later Jira
        write must not then use that original, different spelling: a 404 for
        the malformed spelling is not evidence that the canonical issue is not
        a customer request.

        This check is only used after the issue has matched an internal-only
        project. Unlisted projects retain their existing behavior.

        Args:
            issue_key: The caller-provided Jira issue key.

        Returns:
            The unchanged, canonical issue key.

        Raises:
            ValueError: If normalization would change the key, or if whitespace
                remains in it.
        """
        if not cls._is_canonical_issue_key(issue_key):
            msg = (
                f"Issue key {issue_key!r} belongs to an internal-only project "
                "but is not canonical. Malformed, padded, lowercase, "
                "whitespace, or invisible-character variants are rejected "
                "before checking whether the issue is a JSM customer request."
            )
            raise ValueError(msg)
        return issue_key

    def _comment_body(self, body: Any) -> str:
        """Keep inline code in ADF comments out of the wiki converter."""
        if not isinstance(body, dict):
            return self._clean_text(body or "")

        return adf_comment_body(body)

    def get_issue_comments(
        self, issue_key: str, limit: int = 50
    ) -> list[dict[str, Any]]:
        """
        Get comments for a specific issue.

        Args:
            issue_key: The issue key (e.g. 'PROJ-123')
            limit: Maximum number of comments to return

        Returns:
            List of comments with author, creation date, and content

        Raises:
            Exception: If there is an error getting comments
        """
        try:
            comments = self.jira.issue_get_comments(path_segment(issue_key))

            if not isinstance(comments, dict):
                msg = (
                    "Unexpected return value type from `jira.issue_get_comments`: "
                    f"{type(comments)}"
                )
                logger.error(msg)
                raise TypeError(msg)

            processed_comments = []
            clean_comment = self._comment_cleaner()
            for comment in comments.get("comments", [])[:limit]:
                body = comment.get("body")
                processed_comment = {
                    "id": comment.get("id"),
                    "body": (
                        adf_comment_body(body)
                        if isinstance(body, dict)
                        else clean_comment(body or "")
                    ),
                    "created": str(parse_date(comment.get("created"))),
                    "updated": str(parse_date(comment.get("updated"))),
                    "author": comment.get("author", {}).get("displayName", "Unknown"),
                }
                if restriction := parse_comment_visibility(comment.get("visibility")):
                    processed_comment["visibility"] = restriction
                processed_comments.append(processed_comment)

            return processed_comments
        except Exception as e:
            logger.error(f"Error getting comments for issue {issue_key}: {str(e)}")
            msg = f"Error getting comments: {str(e)}"
            raise Exception(msg) from e

    def _is_servicedesk_request(self, issue_key: str) -> bool:
        """Check whether an issue is a JSM customer request.

        JIRA_INTERNAL_ONLY_PROJECTS names whole projects, but only a JSM
        customer request has a portal view and customer participants. An
        issue raised internally in the same project — an agent-created Task
        or Sub-task, say — has no portal presence, so an ordinary Jira
        comment on it does not reach a customer while it stays that way.

        The distinction matters because the guard would otherwise leave no
        way to comment on such an issue at all: ``public=False`` posts via
        ``rest/servicedeskapi/request/<key>/comment``, which does not exist
        for a non-request, while ``public=True`` or an omitted ``public`` is
        refused by :meth:`_enforce_internal_only_add`.

        The same holds for an explicit ``public`` on any project: the
        ServiceDesk comment API it routes to does not exist for a
        non-request, so the comment takes the ordinary path, and
        ``public=False`` marks it internal with a comment property.

        Fails closed. Only an explicit 404 counts as a negative; every other
        outcome — 403, 5xx, timeout, unexpected body — reports True so the
        guard and the ServiceDesk routing stay in force. add_comment calls
        this only when ``public`` is set or the project is listed in
        JIRA_INTERNAL_ONLY_PROJECTS, so an ordinary comment never pays the
        extra round-trip.

        Args:
            issue_key: The issue key (e.g. 'PROJ-123')

        Returns:
            True if the issue is a JSM customer request, or if that could
            not be established. False only on a definite 404.
        """
        try:
            response = self.jira.get(
                f"rest/servicedeskapi/request/{path_segment(issue_key)}",
                headers={
                    **self.jira.default_headers,
                    "X-ExperimentalApi": "opt-in",
                },
            )
        except HTTPError as exc:
            if _http_status(exc) == 404:
                logger.info(
                    f"{issue_key} is not a JSM customer request; the comment "
                    "uses the ordinary Jira comment path."
                )
                return False
            logger.warning(
                f"Could not establish whether {issue_key} is a JSM customer "
                f"request; treating it as one (fail closed): {exc}"
            )
            return True
        except Exception as exc:  # noqa: BLE001 - any failed probe keeps the guard
            logger.warning(
                f"Could not establish whether {issue_key} is a JSM customer "
                f"request; treating it as one (fail closed): {exc}"
            )
            return True

        if isinstance(response, dict) and response.get("issueId"):
            return True
        logger.warning(
            f"ServiceDesk API returned no issueId for {issue_key}; treating "
            "it as a customer request (fail closed)."
        )
        return True

    def _enforce_internal_only_add(
        self, issue_key: str, *, public: bool | None
    ) -> None:
        """Reject add_comment calls that would post client-visible content
        on a project listed in JIRA_INTERNAL_ONLY_PROJECTS.

        This is the server-side backstop for the client-side PreToolUse
        hook: it protects every MCP client (not only sessions that have the
        hook installed). ``public`` defaults to customer-visible on the
        underlying API when omitted, so an absent value is treated the same
        as ``public=True`` here.

        Args:
            issue_key: The issue key (e.g. 'CC-123')
            public: The 'public' value the caller passed to add_comment

        Raises:
            ValueError: If the project is internal-only and public is not
                exactly False
        """
        if not self._is_internal_only_project(issue_key):
            return
        if public is False:
            return
        msg = (
            f"Issue {issue_key} belongs to a project configured as "
            "internal-only (JIRA_INTERNAL_ONLY_PROJECTS). Automation may "
            "only post internal notes here: call add_comment with "
            "public=False (omitting 'public', or passing public=True, "
            "defaults to a customer-visible comment and is blocked). If "
            "the content is genuinely client-facing, post it as an "
            "internal note prefixed '[DRAFT — client-facing]' and have a "
            "human review and publish it as a public comment."
        )
        raise ValueError(msg)

    def _fetch_servicedesk_comment_is_public(
        self, issue_key: str, comment_id: str
    ) -> bool:
        """Fetch whether a JSM comment is customer-visible via the ServiceDesk API.

        Used by the internal-only-projects guard to check an existing
        comment's visibility before allowing edit_comment to modify it.
        Only called for issues whose project is listed in
        JIRA_INTERNAL_ONLY_PROJECTS, so the extra API round-trip is never
        paid by unaffected projects.

        Args:
            issue_key: The issue key (e.g. 'CC-123')
            comment_id: The ID of the comment to check

        Returns:
            True if the comment is public (customer-visible), False if it
            is internal. Defaults to True (public) if the API response
            omits the field, so ambiguous responses fail closed rather
            than allowing an unverified edit.

        Raises:
            Exception: If the comment's visibility cannot be resolved via
                the ServiceDesk API (e.g. not a JSM issue, or the comment
                does not exist). The guard fails closed: an edit that
                cannot be verified is refused rather than allowed through.
        """
        try:
            url = (
                "rest/servicedeskapi/request/"
                f"{path_segment(issue_key)}/comment/{path_segment(comment_id)}"
            )
            headers = {
                **self.jira.default_headers,
                "X-ExperimentalApi": "opt-in",
            }
            response = self.jira.get(url, headers=headers)
            if not isinstance(response, dict):
                msg = (
                    "Unexpected return value type from ServiceDesk API: "
                    f"{type(response)}"
                )
                logger.error(msg)
                raise TypeError(msg)
            public = response.get("public")
            # Only an actual boolean False proves that the comment is
            # internal. Treat missing, null, string, and numeric values as
            # public so malformed responses fail closed.
            return public is not False
        except Exception as e:
            msg = (
                f"Could not verify the visibility of comment {comment_id} "
                f"on {issue_key} via the ServiceDesk API (required because "
                f"{issue_key} is in an internal-only project): {e}"
            )
            raise Exception(msg) from e

    def _ensure_comment_on_issue(self, issue_key: str, comment_id: str) -> None:
        """Refuse a comment ID that belongs to another issue.

        The project checks (JIRA_PROJECTS_FILTER, JIRA_INTERNAL_ONLY_PROJECTS)
        look at ``issue_key``; they hold only if the comment is on that issue.
        The comment's ``self`` URL names the issue that owns it. The refusal
        reads the same whether the comment is missing or on another issue.
        """
        if not self.config.internal_only_projects and not allowed_project_keys(
            self.config
        ):
            return
        not_found = ValueError(
            f"Comment {comment_id} was not found on issue {issue_key}."
        )
        try:
            issue = self.jira.issue(path_segment(issue_key), fields="project")
            comment = self.jira.issue_get_comment(
                path_segment(issue_key), path_segment(comment_id)
            )
            if comment is None:
                raise not_found
            owner = re.search(r"/issue/([^/]+)/comment/", str(comment["self"]))
            issue_refs = {str(issue.get("id")), str(issue.get("key"))}
        except Exception as e:  # noqa: BLE001 - any failure refuses the edit
            logger.warning(f"Could not resolve comment {comment_id!r}: {e}")
            raise not_found from None
        if owner is None or owner.group(1) not in issue_refs:
            raise not_found

    def _enforce_internal_only_edit(
        self, issue_key: str, comment_id: str, action: str = "edit"
    ) -> None:
        """Reject edit/delete calls that would modify a public comment on a
        project listed in JIRA_INTERNAL_ONLY_PROJECTS.

        This closes the gap the client-side PreToolUse hook cannot cover:
        the hook can inspect the arguments of an edit_comment call, but not
        the *current* visibility of the comment being edited. The server
        fetches that visibility itself before allowing the edit through.

        Args:
            issue_key: The issue key (e.g. 'CC-123')
            comment_id: The ID of the comment being edited
            action: The verb used in the rejection message ('edit'/'delete')

        Raises:
            ValueError: If the project is internal-only and the target
                comment is currently public
        """
        guarded_key = self._internal_only_issue_key(issue_key)
        if guarded_key is None:
            return
        if self._fetch_servicedesk_comment_is_public(guarded_key, comment_id):
            msg = (
                f"Comment {comment_id} on issue {issue_key} is PUBLIC "
                f"(customer-visible). {issue_key}'s project is configured "
                "as internal-only (JIRA_INTERNAL_ONLY_PROJECTS), so "
                f"automation may not {action} public comments there — a human "
                f"must {action} client-facing content directly in Jira. Post a "
                "new internal note (public=False) instead if you need to "
                "add information."
            )
            raise ValueError(msg)

    def add_comment(
        self,
        issue_key: str,
        comment: str,
        visibility: dict[str, str] | None = None,
        public: bool | None = None,  # noqa: FBT001 - keep positional callers working
    ) -> dict[str, Any]:
        """Add a comment to an issue.

        Args:
            issue_key: The issue key (e.g. 'PROJ-123')
            comment: Comment text to add (in Markdown format)
            visibility: (optional) Restrict comment visibility
                (e.g. {"type":"group","value":"jira-users"})
            public: (optional) For JSM customer requests. True for
                customer-visible, False for internal/agent-only. Posted
                via the ServiceDesk API as a raw string; Jira Cloud
                renders it server-side and stores ADF (markdown observed
                to render on Cloud, but without the client-side
                markdown→ADF guarantees of the regular comment path).
                Cannot be combined with visibility on a request. If
                issue_key is definitely not a JSM customer request, the
                comment posts through the ordinary path (visibility then
                applies as usual); public=False also sets the
                sd.public.comment property so the comment stays internal
                if the issue later becomes a request. If issue_key's
                project is listed in JIRA_INTERNAL_ONLY_PROJECTS, only
                public=False is accepted on a request; on a non-request
                public=True is refused and an omitted public is marked
                internal too.

        Returns:
            The created comment details

        Raises:
            ValueError: If both public and visibility are set on a JSM
                request, or if issue_key's project is internal-only and
                either the issue is a request and public is not exactly
                False, or public is True
            Exception: If there is an error adding the comment
        """
        # One classification step decides whether the issue is a JSM customer
        # request. It is needed when the caller set `public` (which routes to
        # the ServiceDesk API) or when the project is listed in
        # JIRA_INTERNAL_ONLY_PROJECTS (whose guard names a project, while the
        # leak it prevents is per issue). The ServiceDesk comment API does not
        # exist for a non-request, so the ordinary comment path is the only
        # one that works there. That comment is still stored as
        # customer-visible and reaches the portal if the issue later becomes a
        # request, so public=False carries the internal-note property. In a
        # guarded project every comment there does: the guard counts an
        # omitted public as customer-visible, and refuses public=True as it
        # does on a request.
        # _is_servicedesk_request fails closed: anything short of a definite
        # 404 keeps `public` routing to the ServiceDesk API and keeps the
        # guard in force. A plain comment (public None) on an unlisted
        # project skips the lookup entirely.
        #
        # A 404 only says something about the spelling that was probed, so
        # only a canonical key may be classified as a non-request. Guarded
        # projects reject non-canonical keys outright (the shared project
        # matcher accounts for URL normalization before classifying the key);
        # elsewhere a non-canonical key simply skips the probe and keeps the
        # existing ServiceDesk routing.
        guarded_key = self._internal_only_issue_key(issue_key)
        guarded = guarded_key is not None
        internal_note = False
        if guarded_key is not None:
            issue_key = self._require_canonical_guarded_issue_key(guarded_key)
        if (
            (guarded or public is not None)
            and self._is_canonical_issue_key(issue_key)
            and not self._is_servicedesk_request(issue_key)
        ):
            if guarded and public is True:
                self._enforce_internal_only_add(issue_key, public=public)
            if public is not None:
                logger.info(
                    f"{issue_key} is not a JSM customer request, so the "
                    f"public={public} comment posts through the ordinary Jira "
                    "comment path."
                )
            internal_note = public is False or guarded
            public = None
        else:
            self._enforce_internal_only_add(issue_key, public=public)

        # ServiceDesk API path for internal/public comments
        if public is not None:
            if visibility is not None:
                raise ValueError(
                    "Cannot use both 'public' and 'visibility'. "
                    "'public' uses the ServiceDesk API which "
                    "does not support Jira visibility "
                    "restrictions."
                )
            # Deliberately no fallback: downgrading a failed internal-comment
            # request to an ordinary Jira comment could publish it to the
            # customer portal. An internal comment either posts as internal or
            # it fails.
            return self._add_servicedesk_comment(issue_key, comment, public)

        try:
            # Convert Markdown to Jira's markup format
            jira_formatted_comment = self._markdown_to_jira(comment)

            data: dict[str, Any] = {"body": jira_formatted_comment}
            if visibility:
                data["visibility"] = visibility
            # No retry without the property if this post fails: that would
            # publish an intended-internal comment.
            if internal_note:
                data["properties"] = [_INTERNAL_NOTE_PROPERTY]

            # Use v3 API on Cloud for ADF comments
            if isinstance(jira_formatted_comment, dict) and self.config.is_cloud:
                result = self._post_api3(
                    f"issue/{path_segment(issue_key)}/comment", data
                )
            elif not isinstance(jira_formatted_comment, str):
                raise TypeError("Expected wiki text for a Server/DC comment")
            elif internal_note:
                # issue_add_comment cannot send properties.
                result = self.jira.post(
                    f"rest/api/2/issue/{path_segment(issue_key)}/comment",
                    data=data,
                )
            else:
                result = self.jira.issue_add_comment(
                    path_segment(issue_key), jira_formatted_comment, visibility
                )
            if not isinstance(result, dict):
                msg = (
                    f"Unexpected return value type from the comment API: {type(result)}"
                )
                logger.error(msg)
                raise TypeError(msg)

            created_comment = {
                "id": result.get("id"),
                "body": self._comment_body(result.get("body")),
                "created": str(parse_date(result.get("created"))),
                "author": result.get("author", {}).get("displayName", "Unknown"),
            }
            if restriction := parse_comment_visibility(result.get("visibility")):
                created_comment["visibility"] = restriction
            return created_comment
        except Exception as e:
            logger.error(f"Error adding comment to issue {issue_key}: {str(e)}")
            msg = f"Error adding comment: {str(e)}"
            raise Exception(msg) from e

    def _add_servicedesk_comment(
        self,
        issue_key: str,
        comment: str,
        public: bool,  # noqa: FBT001 - keep the positional forwarding contract
    ) -> dict[str, Any]:
        """Add a comment via the ServiceDesk API.

        Supports internal (agent-only) and public (customer-visible)
        comments on JSM issues. The body is posted as a raw string —
        unlike the regular comment path, NO client-side markdown→ADF
        conversion happens here (the ServiceDesk ``body`` field is a
        string and would not accept an ADF dict). Jira Cloud renders the
        string server-side and stores ADF; markdown constructs (bold,
        lists, tables) have been observed to render correctly on Cloud,
        but that server-side rendering fidelity is undocumented and the
        deterministic markdown→ADF guarantees of the regular comment
        path do NOT apply here.

        Args:
            issue_key: The issue key (e.g. 'PROJ-123')
            comment: Comment text (Markdown; rendered server-side by
                Jira, see above)
            public: True for customer-visible, False for internal

        Returns:
            The created comment details

        Raises:
            Exception: If the issue is not a JSM issue or API fails
        """
        try:
            url = f"rest/servicedeskapi/request/{path_segment(issue_key)}/comment"
            data = {"body": comment, "public": public}
            headers = {
                **self.jira.default_headers,
                "X-ExperimentalApi": "opt-in",
            }
            response = self.jira.post(
                url,
                data=data,
                headers=headers,
            )
            if not isinstance(response, dict):
                msg = (
                    "Unexpected return value type from "
                    f"ServiceDesk API: {type(response)}"
                )
                logger.error(msg)
                raise TypeError(msg)

            body_text = response.get("body", "")
            # ServiceDesk API returns DateDTO format
            created_dto = response.get("created", {})
            created_str = (
                created_dto.get("iso8601", "")
                if isinstance(created_dto, dict)
                else str(created_dto)
            )
            author_data = response.get("author", {})
            author_name = author_data.get("displayName", "Unknown")

            return {
                "id": str(response.get("id", "")),
                "body": self._clean_text(body_text),
                "created": (str(parse_date(created_str)) if created_str else ""),
                "author": author_name,
                "public": response.get("public", public),
            }
        except Exception as e:
            error_msg = str(e)
            # Prefer the status carried on the exception. Matching on the
            # message alone misses a status whose response body is empty:
            # str(e) is then "", and the caller gets the generic message
            # below with nothing after the colon.
            status = _http_status(e)
            if status == 403 or "403" in error_msg or "forbidden" in error_msg.lower():
                msg = (
                    f"Issue {issue_key} is not a JSM service "
                    f"desk issue or you lack permission: "
                    f"{error_msg or 'HTTP 403'}"
                )
                raise Exception(msg) from e
            if status == 404 or "404" in error_msg or "not found" in error_msg.lower():
                msg = (
                    f"Issue {issue_key} is not a JSM service "
                    f"desk issue or does not exist: "
                    f"{error_msg or 'HTTP 404'}"
                )
                raise Exception(msg) from e
            msg = (
                f"Error adding ServiceDesk comment to {issue_key}: "
                f"{error_msg or type(e).__name__}"
            )
            raise Exception(msg) from e

    def _preserve_cloud_comment_media(
        self,
        issue_key: str,
        comment_id: str,
        comment_adf: dict[str, Any],
    ) -> dict[str, Any]:
        """Keep the media nodes an edited Cloud comment already carried.

        ``edit_comment`` rewrites the whole body from Markdown, which drops any
        ``mediaSingle``/``mediaGroup`` node the comment had. Jira treats the
        attachment behind a dropped node as orphaned and deletes it, so the
        file itself is lost. Read the current body and carry its media over,
        the same way ``update_issue`` does for descriptions.
        """
        try:
            current = self.jira.get(
                f"rest/api/3/issue/{path_segment(issue_key)}"
                f"/comment/{path_segment(comment_id)}"
            )
            if not isinstance(current, dict):
                return comment_adf
            current_body = current.get("body")
            if not isinstance(current_body, dict):
                return comment_adf
            return merge_adf_with_preserved_media(
                target_adf=comment_adf,
                source_adf=current_body,
            )
        except (HTTPError, OSError, TypeError, ValueError) as exc:
            logger.warning(
                "Failed to preserve existing media on comment %s of %s: %s",
                comment_id,
                issue_key,
                exc,
            )
            return comment_adf

    def edit_comment(
        self,
        issue_key: str,
        comment_id: str,
        comment: str,
        visibility: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """
        Edit an existing comment on an issue.

        Args:
            issue_key: The issue key (e.g. 'PROJ-123')
            comment_id: The ID of the comment to edit
            comment: Updated comment text (in Markdown format)
            visibility: (optional) Restrict comment visibility
                (e.g. {"type":"group","value":"jira-users"})

        Returns:
            The updated comment details

        Raises:
            ValueError: If issue_key's project is listed in
                JIRA_INTERNAL_ONLY_PROJECTS and the target comment is
                currently public (customer-visible)
            Exception: If there is an error editing the comment, or if
                the target comment's visibility cannot be verified for
                an internal-only project
        """
        self._ensure_comment_on_issue(issue_key, comment_id)
        self._enforce_internal_only_edit(issue_key, comment_id)

        try:
            # Convert Markdown to Jira's markup format
            jira_formatted_comment = self._markdown_to_jira(comment)

            # Use v3 API on Cloud for ADF comments
            if isinstance(jira_formatted_comment, dict) and self.config.is_cloud:
                # Rewriting the body from Markdown drops the media nodes the
                # comment already had, and Jira deletes the attachment behind
                # a dropped node — the file is gone, not just unlinked.
                data: dict[str, Any] = {
                    "body": self._preserve_cloud_comment_media(
                        issue_key, comment_id, jira_formatted_comment
                    )
                }
                if visibility:
                    data["visibility"] = visibility
                result = self._put_api3(
                    f"issue/{path_segment(issue_key)}"
                    f"/comment/{path_segment(comment_id)}",
                    data,
                )
            elif not isinstance(jira_formatted_comment, str):
                raise TypeError("Expected wiki text for a Server/DC comment")
            else:
                result = self.jira.issue_edit_comment(
                    path_segment(issue_key),
                    path_segment(comment_id),
                    jira_formatted_comment,
                    visibility,
                )
            if not isinstance(result, dict):
                msg = (
                    "Unexpected return value type from `jira.issue_edit_comment`: "
                    f"{type(result)}"
                )
                logger.error(msg)
                raise TypeError(msg)

            edited_comment = {
                "id": result.get("id"),
                "body": self._comment_body(result.get("body")),
                "updated": str(parse_date(result.get("updated"))),
                "author": result.get("author", {}).get("displayName", "Unknown"),
            }
            if restriction := parse_comment_visibility(result.get("visibility")):
                edited_comment["visibility"] = restriction
            return edited_comment
        except Exception as e:
            logger.error(
                f"Error editing comment {comment_id} on issue {issue_key}: {str(e)}"
            )
            msg = f"Error editing comment: {str(e)}"
            raise Exception(msg) from e

    def delete_comment(self, issue_key: str, comment_id: str) -> bool:
        """
        Delete a comment from an issue.

        Args:
            issue_key: The issue key (e.g. 'PROJ-123')
            comment_id: The ID of the comment to delete

        Returns:
            True if the comment was deleted successfully

        Raises:
            ValueError: If the comment belongs to another issue while a
                project restriction is configured, or if issue_key's project
                is listed in JIRA_INTERNAL_ONLY_PROJECTS and the target
                comment is currently public (customer-visible)
            Exception: If there is an error deleting the comment
        """
        self._ensure_comment_on_issue(issue_key, comment_id)
        # Removing a customer-visible comment changes what the portal shows
        # just as editing one does, so the guard covers this route too.
        self._enforce_internal_only_edit(issue_key, comment_id, action="delete")

        try:
            resource = (
                f"issue/{path_segment(issue_key)}/comment/{path_segment(comment_id)}"
            )
            # Use v3 on Cloud for consistency with the other comment writes;
            # the library exposes no comment-deletion helper, so issue a raw
            # DELETE.
            if self.config.is_cloud:
                self._delete_api3(resource)
            else:
                self.jira.delete(self.jira.resource_url(resource))
            return True
        except Exception as e:
            logger.error(
                f"Error deleting comment {comment_id} on issue {issue_key}: {str(e)}"
            )
            msg = f"Error deleting comment: {str(e)}"
            raise Exception(msg) from e

    def add_comment_adf(
        self,
        issue_key: str,
        adf_body: dict[str, Any],
        visibility: dict[str, str] | None = None,
        comment_id: str | None = None,
        *,
        internal_note: bool = False,
    ) -> dict[str, Any]:
        """
        Add a comment from a pre-built ADF document, or replace one's body.

        Used for rich comments that Markdown cannot express, such as inline
        media (screenshots embedded in the body). Cloud only, since the v3 API
        is what accepts ADF.

        Args:
            issue_key: The issue key (e.g. 'PROJ-123')
            adf_body: A complete ADF document (``version``/``type``/``content``)
            visibility: (optional) Restrict comment visibility
            comment_id: (optional) Replace this existing comment's body instead
                of adding a new comment. Media the comment already carries is
                kept. The caller is responsible for the edit guards.
            internal_note: Mark a new comment internal with the
                ``sd.public.comment`` property

        Returns:
            The created (or updated) comment details

        Raises:
            ValueError: If the Jira instance is not Cloud
            _CommentWrittenError: If Jira stored the comment but its response
                could not be read
            Exception: If there is an error adding the comment
        """
        if not self.config.is_cloud:
            raise ValueError(
                "ADF comments (inline media) are supported on Jira Cloud only."
            )

        try:
            data: dict[str, Any] = {"body": adf_body}
            if visibility:
                data["visibility"] = visibility
            resource = f"issue/{path_segment(issue_key)}/comment"
            if comment_id:
                # Jira deletes the attachment behind a media node an edit
                # drops, so carry the existing media over as edit_comment does.
                data["body"] = self._preserve_cloud_comment_media(
                    issue_key, comment_id, adf_body
                )
                result = self._put_api3(f"{resource}/{path_segment(comment_id)}", data)
            else:
                # No retry without the property if this post fails: that would
                # publish an intended-internal comment.
                if internal_note:
                    data["properties"] = [_INTERNAL_NOTE_PROPERTY]
                result = self._post_api3(resource, data)
        except Exception as e:
            verb = "editing" if comment_id else "adding"
            logger.error(f"Error {verb} ADF comment on issue {issue_key}: {str(e)}")
            msg = f"Error {verb} ADF comment: {str(e)}"
            raise Exception(msg) from e

        try:
            if not isinstance(result, dict):
                msg = f"Unexpected return value type from the v3 API: {type(result)}"
                raise TypeError(msg)

            # Mirror add_comment / edit_comment, which report created / updated.
            date_key = "updated" if comment_id else "created"
            written_comment = {
                "id": result.get("id"),
                "body": self._comment_body(result.get("body")),
                date_key: str(parse_date(result.get(date_key))),
                "author": result.get("author", {}).get("displayName", "Unknown"),
            }
            if restriction := parse_comment_visibility(result.get("visibility")):
                written_comment["visibility"] = restriction
            return written_comment
        except Exception as e:
            msg = (
                f"The comment on issue {issue_key} was saved, but Jira's response "
                f"could not be read: {str(e)}"
            )
            logger.error(msg)
            raise _CommentWrittenError(msg) from e

    @staticmethod
    def _resolve_media_sources(media: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Turn caller-supplied media entries into filename/content pairs.

        Each entry supplies exactly one source: ``file_path`` (read from disk)
        or ``content`` (raw bytes the caller already holds, such as decoded
        base64). File reads are confined to the server workspace by
        :func:`validate_safe_path`, so a caller cannot use a comment to
        exfiltrate an arbitrary file from the host.

        Args:
            media: Ordered list of media entries.

        Returns:
            An ordered list of ``{"filename": str, "content": bytes}`` dicts.

        Raises:
            ValueError: If an entry names no source, names both, is missing a
                filename for inline content, escapes the workspace, does not
                exist, or exceeds the attachment size limit.
        """
        resolved: list[dict[str, Any]] = []

        for index, entry in enumerate(media):
            if not isinstance(entry, dict):
                raise ValueError(f"media[{index}] must be a JSON object.")

            file_path = entry.get("file_path")
            content = entry.get("content")
            filename = entry.get("filename")

            if file_path and content is not None:
                raise ValueError(
                    f"media[{index}]: provide 'file_path' OR inline content, not both."
                )

            if file_path:
                # Confine the read to the workspace before it happens: an
                # absolute or traversing path would otherwise let a caller
                # attach any file the server process can read.
                safe_path = validate_safe_path(file_path)
                if not safe_path.is_file():
                    raise ValueError(f"media[{index}]: file not found: {file_path}")
                # Read from the verified descriptor so a symlink swapped in
                # after the check cannot redirect the read.
                # One byte past the limit is enough to refuse a larger file.
                with open_confined(safe_path, "rb") as fh:
                    content = fh.read(ATTACHMENT_MAX_BYTES + 1)
                filename = filename or safe_path.name
            elif content is None:
                raise ValueError(f"media[{index}]: needs 'file_path' or content.")
            elif not filename:
                raise ValueError(
                    f"media[{index}]: 'filename' is required with inline content."
                )

            if not isinstance(content, bytes):
                raise ValueError(f"media[{index}]: content must be bytes.")
            if not content:
                raise ValueError(f"media[{index}]: content is empty.")
            if len(content) > ATTACHMENT_MAX_BYTES:
                raise ValueError(
                    f"media[{index}]: '{filename}' exceeds the "
                    f"{ATTACHMENT_MAX_BYTES} byte limit."
                )

            resolved.append({"filename": str(filename), "content": content})

        return resolved

    @staticmethod
    def _plan_media_comment(body: str, filenames: list[str]) -> list[dict[str, Any]]:
        """Split a Markdown body into ordered text and media placeholders.

        A placeholder is Markdown image syntax whose target is either
        ``media:<index>`` or the filename of a media entry. Image syntax that
        matches neither is left in the text, where ``markdown_to_adf`` handles
        it as ordinary Markdown, and so are placeholders in code or with an alt
        text over 1,000 characters. A filename with spaces cannot be a target;
        use its index. Media the body never references is appended after the
        text, in the order supplied.

        Args:
            body: The comment body in Markdown.
            filenames: Filenames of the resolved media entries, in order.

        Returns:
            An ordered list of ``{"type": "text", "text": ...}`` and
            ``{"type": "media", "index": ...}`` segments.

        Raises:
            ValueError: If a ``media:<index>`` placeholder is malformed or out
                of range.
        """
        by_name: dict[str, int] = {}
        for position, name in enumerate(filenames):
            # First occurrence wins, so duplicate filenames stay deterministic.
            by_name.setdefault(name, position)

        segments: list[dict[str, Any]] = []
        referenced: set[int] = set()
        cursor = 0

        for match in _MEDIA_PLACEHOLDER_RE.finditer(body):
            target = match.group("target")
            if target is None:
                # Code: leave it as it is.
                continue
            if target.startswith("media:"):
                raw_index = target[len("media:") :]
                if not raw_index.isdigit():
                    raise ValueError(
                        f"Invalid media placeholder '{target}': "
                        "expected 'media:<index>'."
                    )
                index = int(raw_index)
                if index >= len(filenames):
                    raise ValueError(
                        f"Media placeholder '{target}' refers to media[{index}], "
                        f"but only {len(filenames)} media entries were given."
                    )
            elif target in by_name:
                index = by_name[target]
            else:
                # Not one of ours, so leave it in the surrounding text.
                continue

            segments.append({"type": "text", "text": body[cursor : match.start()]})
            segments.append({"type": "media", "index": index})
            referenced.add(index)
            cursor = match.end()

        segments.append({"type": "text", "text": body[cursor:]})
        segments.extend(
            {"type": "media", "index": position}
            for position in range(len(filenames))
            if position not in referenced
        )
        return segments

    def add_comment_with_media(
        self,
        issue_key: str,
        body: str,
        media: list[dict[str, Any]],
        visibility: dict[str, str] | None = None,
        comment_id: str | None = None,
    ) -> dict[str, Any]:
        """
        Add (or edit) a Jira Cloud comment whose body embeds images inline.

        Each media entry is uploaded as an issue attachment, its Media Services
        file UUID is resolved, and the image is embedded in the comment body at
        the position of its placeholder, giving the text -> screenshot -> text
        -> screenshot layout that a plain-text comment cannot express.

        If any step fails, every attachment uploaded during this call is
        deleted again, so a failed comment leaves no orphans behind. Once Jira
        has stored the comment, its images are kept.

        Args:
            issue_key: The issue key (e.g. 'PROJ-123')
            body: Comment body in Markdown, optionally containing
                ``![alt](media:0)`` or ``![alt](filename)`` placeholders
            media: Ordered media entries, each with ``file_path`` or raw
                ``content`` bytes (plus ``filename`` for inline content)
            visibility: (optional) Restrict comment visibility
            comment_id: (optional) Replace this existing comment's body
                instead of adding a new comment. Images the comment already
                embedded are kept, after the new body.

        Returns:
            A dict with the created (or updated) ``comment`` and the
            ``embedded`` attachments (filename, attachment id, media id)

        Raises:
            ValueError: If the instance is not Cloud, the media entries or
                placeholders are invalid, the comment to edit is on another
                issue, or issue_key's project is listed in
                JIRA_INTERNAL_ONLY_PROJECTS and the guard rejects the write (a
                new inline-media comment on a JSM request is always
                customer-visible; an edit is rejected when the target comment
                is public)
            Exception: If an upload, media-id resolution, or the comment write
                fails
        """
        if not self.config.is_cloud:
            raise ValueError("Inline media comments are supported on Jira Cloud only.")
        if not media:
            raise ValueError("At least one media entry is required.")

        internal_note = False
        if comment_id:
            # Same guards as edit_comment, checked before anything is uploaded.
            self._ensure_comment_on_issue(issue_key, comment_id)
            self._enforce_internal_only_edit(issue_key, comment_id)
        else:
            # Same rules as add_comment with public omitted: refused on a JSM
            # request in an internal-only project, and marked internal on any
            # other issue there.
            guarded_key = self._internal_only_issue_key(issue_key)
            if guarded_key is not None:
                issue_key = self._require_canonical_guarded_issue_key(guarded_key)
                if self._is_servicedesk_request(issue_key):
                    msg = (
                        f"Issue {issue_key} is a JSM request in a project "
                        "configured as internal-only (JIRA_INTERNAL_ONLY_PROJECTS). "
                        "Inline images cannot be posted as an internal note, so "
                        "post the text with public=False and without media."
                    )
                    raise ValueError(msg)
                internal_note = True

        # Validate and read every source before anything is uploaded, so bad
        # input never leaves a partial upload behind.
        resolved = self._resolve_media_sources(media)
        plan = self._plan_media_comment(body, [item["filename"] for item in resolved])

        uploaded_ids: list[str] = []
        embedded: list[dict[str, Any]] = []
        media_nodes: dict[int, dict[str, Any]] = {}

        # The attachment methods live on AttachmentsMixin, which JiraFetcher
        # composes alongside this mixin. Declaring the dependency by cast keeps
        # CommentsMixin instantiable on its own, which inheriting the Protocol
        # (whose members are abstract) would not.
        attachments = cast(AttachmentMediaOperationsProto, self)

        try:
            for index, item in enumerate(resolved):
                filename = item["filename"]
                content = item["content"]
                upload = attachments.upload_attachment_from_content(
                    issue_key, filename, content
                )
                if not upload.get("success"):
                    raise ValueError(
                        f"media[{index}]: attachment upload failed: "
                        f"{upload.get('error')}"
                    )

                attachment_id = upload.get("id")
                if not attachment_id:
                    raise ValueError(
                        f"media[{index}]: could not determine the attachment id "
                        "after upload."
                    )
                # Track immediately, so a later resolve/post failure rolls this
                # upload back too.
                uploaded_ids.append(str(attachment_id))

                media_id = attachments.get_attachment_media_id(str(attachment_id))
                if not media_id:
                    raise ValueError(
                        f"media[{index}]: could not resolve the Media Services "
                        f"id for attachment {attachment_id}. Jira Cloud's "
                        "attachment-content endpoint returned no parseable "
                        "media redirect (this happens behind some OAuth "
                        "gateways and proxies; the server log records the HTTP "
                        "status and redirect target)."
                    )

                node: dict[str, Any] = {"type": "media", "media_id": media_id}
                dimensions = get_image_dimensions(content)
                if dimensions is not None:
                    node["width"], node["height"] = dimensions
                media_nodes[index] = node
                embedded.append(
                    {
                        "filename": filename,
                        "attachment_id": str(attachment_id),
                        "media_id": media_id,
                    }
                )

            segments = [
                media_nodes[segment["index"]] if segment["type"] == "media" else segment
                for segment in plan
            ]
            adf_body = build_media_comment_adf(segments, self.config.url or "")
            comment = self.add_comment_adf(
                issue_key,
                adf_body,
                visibility,
                comment_id=comment_id,
                internal_note=internal_note,
            )
        except _CommentWrittenError:
            # The comment refers to these images: do not remove them.
            raise
        except Exception:
            self._rollback_attachments(issue_key, uploaded_ids)
            raise

        return {"comment": comment, "embedded": embedded}

    def _rollback_attachments(self, issue_key: str, attachment_ids: list[str]) -> None:
        """Best-effort deletion of attachments uploaded by a failed operation."""
        if not attachment_ids:
            return
        removed: list[str] = []
        for attachment_id in attachment_ids:
            try:
                self.jira.remove_attachment(path_segment(attachment_id))
                removed.append(attachment_id)
            except Exception as exc:  # noqa: BLE001 - cleanup must not mask the cause
                logger.warning(
                    "Failed to roll back attachment %s on %s: %s",
                    attachment_id,
                    issue_key,
                    exc,
                )
        logger.info(
            "Rolled back %d attachment(s) on %s after a failed media comment: %s",
            len(removed),
            issue_key,
            removed,
        )
