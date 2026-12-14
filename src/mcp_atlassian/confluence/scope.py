"""Resolve Confluence identifiers to spaces and enforce CONFLUENCE_SPACES_FILTER.

Content IDs (pages, blog posts, folders, attachments, comments) are resolved
through the API to the space that holds them. Cloud OAuth deployments use the
v2 API because the v1 content endpoints are not available there; every other
deployment uses v1 ``/rest/api/content/{id}?expand=space``. A check that cannot
resolve the identifier denies it.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from requests.exceptions import RequestException

from ..exceptions import ScopeViolationError
from ..utils.urls import path_segment
from .client import ConfluenceClient

logger = logging.getLogger("mcp-atlassian")

_FILTER_NAME = "CONFLUENCE_SPACES_FILTER"
PERSONAL_SPACE_WILDCARD = "~*"
CURRENT_USER_PERSONAL_SPACE = "~"
_UNSET = object()
_SCOPE_ERRORS = (RequestException, LookupError, ValueError, TypeError, AttributeError)

# v2 endpoints that can own a content ID, tried in order. Entries with a parent
# field are attached to another piece of content rather than to a space.
_V2_CONTENT_ENDPOINTS: tuple[str, ...] = (
    "pages",
    "blogposts",
    "folders",
    "whiteboards",
    "databases",
    "attachments",
    "footer-comments",
    "inline-comments",
)
_V2_PARENT_FIELDS: tuple[str, ...] = ("pageId", "blogPostId", "parentId")
_MAX_PARENT_HOPS = 3
_MAX_TEMPLATE_PAGES = 10


def _denied(kind: str, value: object) -> ScopeViolationError:
    return ScopeViolationError(
        f"Confluence {kind} '{value}' is outside the configured {_FILTER_NAME} "
        "or could not be verified."
    )


@contextmanager
def _denied_as(kind: str, value: object) -> Iterator[None]:
    """Report a denial of a resolved parent as a denial of the caller's value.

    The denial text names only what the caller passed, so it reads the same
    whether the object is missing or resolves outside the allowlist.
    """
    try:
        yield
    except ScopeViolationError:
        raise _denied(kind, value) from None


def allowed_space_keys(config: object) -> frozenset[str] | None:
    """Return the upper-cased CONFLUENCE_SPACES_FILTER keys of ``config``, or None."""
    raw = getattr(config, "spaces_filter", None)
    if not isinstance(raw, str):
        return None
    keys = frozenset(k.strip().upper() for k in raw.split(",") if k.strip())
    return keys or None


def _has_control_chars(value: str) -> bool:
    """Return True if ``value`` contains any ASCII control character."""
    return any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value)


def is_concrete_space_key(space_key: object) -> bool:
    """Return True if ``space_key`` is a valid concrete space key string.

    Rejects non-strings, empty or whitespace-only strings, reserved allowlist
    directives (``~`` and ``~*``), and strings containing ASCII control
    characters (checked before whitespace stripping so leading/trailing
    ``\\t``/``\\n``/``\\r`` are also rejected). Does not require a ``~`` prefix,
    since personal space keys on some deployments are numeric or arbitrary keys
    classified by ``space.type``.
    """
    if not isinstance(space_key, str) or _has_control_chars(space_key):
        return False
    stripped = space_key.strip()
    if not stripped:
        return False
    return stripped not in (PERSONAL_SPACE_WILDCARD, CURRENT_USER_PERSONAL_SPACE)


def _normalize_space_type(raw_type: object) -> tuple[bool, str | None]:
    """Classify a raw ``space.type`` value as ``(is_valid, normalized_or_none)``.

    Returns ``(True, None)`` when ``type`` is absent, ``None``, or empty
    string (meaning unresolved), ``(False, None)`` for non-string malformed
    values, and ``(True, lowered)`` for non-empty strings.
    """
    if raw_type is _UNSET or raw_type is None:
        return True, None
    if not isinstance(raw_type, str):
        return False, None
    cleaned = raw_type.strip().lower()
    if not cleaned:
        return True, None
    return True, cleaned


def _uses_v2_for_scope(client: ConfluenceClient) -> bool:
    return client.config.auth_type == "oauth" and bool(client.config.is_cloud)


def _scope_get(
    client: ConfluenceClient, url: str, params: dict[str, str] | None = None
) -> Any:
    response = client.confluence._session.get(url, params=params)
    response.raise_for_status()
    return response.json()


def _resolve_space_type(client: ConfluenceClient, space_key: str) -> object:
    """Resolve authoritative ``space.type`` for ``space_key``."""
    target = space_key.strip().upper()
    if _uses_v2_for_scope(client):
        data = _scope_get(
            client,
            f"{client.confluence.url.rstrip('/')}/api/v2/spaces",
            params={"keys": space_key},
        )
        results = data.get("results") if isinstance(data, dict) else None
        if not isinstance(results, list):
            msg = f"Unexpected v2 spaces response for {space_key!r}"
            raise ValueError(msg)
        match = next(
            (
                item
                for item in results
                if isinstance(item, dict)
                and isinstance(item.get("key"), str)
                and item["key"].strip().upper() == target
            ),
            None,
        )
        if match is None:
            msg = f"Space {space_key!r} not found through the v2 API"
            raise ValueError(msg)
        return match.get("type", _UNSET)

    data = _scope_get(
        client,
        f"{client._v1_rest_base_url()}/rest/api/space/{path_segment(space_key)}",
    )
    if not isinstance(data, dict):
        msg = f"Unexpected v1 space response for {space_key!r}"
        raise ValueError(msg)
    returned_key = data.get("key")
    if not isinstance(returned_key, str) or returned_key.strip().upper() != target:
        msg = f"Missing or mismatched space key in v1 space response for {space_key!r}"
        raise ValueError(msg)
    return data.get("type", _UNSET)


def resolve_current_user_personal_space_key(client: ConfluenceClient) -> str | None:
    """Resolve the authenticated user's personal space key via Confluence REST API.

    Calls ``/rest/api/user/current?expand=personalSpace`` using the client's
    session (configured with ``config.timeout`` by ``ConfluenceClient``). If
    ``personalSpace`` omits ``type`` (or supplies an empty/null ``type``), it
    verifies ``space.type == "personal"`` via the authoritative v1/v2 space
    endpoint before accepting and caching the key on the client instance.

    Returns:
        The concrete personal space key, or ``None`` if the response indicates
        an anonymous user, omits ``personalSpace``, or contains contradictory,
        non-personal, or malformed personal-space metadata. Only verified keys
        are cached so transient failures or missing spaces can be re-checked
        later.

    Raises:
        ValueError: If the API returns a non-dict JSON payload.
        HTTPError: On HTTP errors from the Confluence REST API.
        requests.RequestException: On transport or network errors.
    """
    cached = getattr(client, "_cached_personal_space_key", None)
    if isinstance(cached, str) and cached:
        return cached

    url = f"{client._v1_rest_base_url()}/rest/api/user/current"
    data = _scope_get(client, url, params={"expand": "personalSpace"})
    if not isinstance(data, dict):
        msg = "Confluence current user response is not a JSON object"
        raise ValueError(msg)

    user_type = data.get("type")
    if isinstance(user_type, str) and user_type.strip().lower() == "anonymous":
        return None

    personal_space = data.get("personalSpace")
    if not isinstance(personal_space, dict):
        return None

    key = personal_space.get("key")
    if not isinstance(key, str) or not is_concrete_space_key(key):
        return None
    resolved = key.strip()

    type_valid, resolved_type = _normalize_space_type(
        personal_space.get("type", _UNSET)
    )
    if not type_valid:
        return None
    if resolved_type is None:
        fetched_type = _resolve_space_type(client, resolved)
        type_valid, resolved_type = _normalize_space_type(fetched_type)
        if not type_valid:
            return None
    if resolved_type != "personal":
        return None

    client._cached_personal_space_key = resolved
    return resolved


class ScopeMixin(ConfluenceClient):
    """Space-allowlist checks shared by every Confluence tool."""

    def allowed_spaces(self) -> frozenset[str] | None:
        """Return the upper-cased CONFLUENCE_SPACES_FILTER keys, or None."""
        return allowed_space_keys(self.config)

    def _uses_v2_for_scope(self) -> bool:
        return _uses_v2_for_scope(self)

    def _scope_get(self, url: str, params: dict[str, str] | None = None) -> Any:
        return _scope_get(self, url, params=params)

    def _v2_space_info(self, space_id: object) -> tuple[str, object]:
        data = self._scope_get(
            f"{self.confluence.url.rstrip('/')}/api/v2/spaces/{path_segment(space_id)}"
        )
        key = data.get("key") if isinstance(data, dict) else None
        if not isinstance(key, str) or not key:
            msg = f"No key in v2 space response for {space_id!r}"
            raise ValueError(msg)
        space_type = data.get("type", _UNSET) if isinstance(data, dict) else _UNSET
        return key, space_type

    def _v2_space_key(self, space_id: object) -> str:
        key, _ = self._v2_space_info(space_id)
        return key

    def _v2_content_space_info(
        self, content_id: object, hops: int = 0
    ) -> tuple[str, object]:
        base = self.confluence.url.rstrip("/")
        segment = path_segment(content_id)
        for endpoint in _V2_CONTENT_ENDPOINTS:
            try:
                data = self._scope_get(f"{base}/api/v2/{endpoint}/{segment}")
            except RequestException as e:
                status = (
                    e.response.status_code
                    if getattr(e, "response", None) is not None
                    else None
                )
                if status in (400, 404):
                    continue
                raise
            if not isinstance(data, dict):
                continue
            space_id = data.get("spaceId")
            if space_id:
                return self._v2_space_info(space_id)
            for field in _V2_PARENT_FIELDS:
                parent_id = data.get(field)
                if parent_id and hops < _MAX_PARENT_HOPS:
                    return self._v2_content_space_info(parent_id, hops + 1)
            msg = f"v2 {endpoint} {content_id!r} has no space or parent"
            raise ValueError(msg)
        msg = f"Content {content_id!r} not found through the v2 API"
        raise ValueError(msg)

    def _v2_content_space_key(self, content_id: object, hops: int = 0) -> str:
        key, _ = self._v2_content_space_info(content_id, hops)
        return key

    def _v1_content_space_info(self, content_id: object) -> tuple[str, object]:
        data = self._scope_get(
            f"{self._v1_rest_base_url()}/rest/api/content/{path_segment(content_id)}",
            params={"expand": "space"},
        )
        space = (data or {}).get("space") or {}
        key = space.get("key") if isinstance(space, dict) else None
        if not isinstance(key, str) or not key:
            msg = f"No space in v1 content response for {content_id!r}"
            raise ValueError(msg)
        space_type = space.get("type", _UNSET) if isinstance(space, dict) else _UNSET
        return key, space_type

    def _v1_content_space_key(self, content_id: object) -> str:
        key, _ = self._v1_content_space_info(content_id)
        return key

    def _resolve_space_type(self, space_key: str) -> object:
        """Resolve authoritative ``space.type`` for ``space_key``."""
        return _resolve_space_type(self, space_key)

    @staticmethod
    def _normalize_space_type(raw_type: object) -> tuple[bool, str | None]:
        """Classify a raw ``space.type`` value as ``(is_valid, normalized_or_none)``."""
        return _normalize_space_type(raw_type)

    def _ensure_space_allowed(
        self, space_key: object, *, space_type: object = _UNSET
    ) -> None:
        """Check ``space_key`` and optional ``space_type`` against allowlist."""
        allowed = self.allowed_spaces()
        if allowed is None:
            return
        if not isinstance(space_key, str) or not is_concrete_space_key(space_key):
            raise _denied("space", space_key)

        normalized = space_key.strip().upper()
        if normalized in allowed:
            return

        has_wildcard = PERSONAL_SPACE_WILDCARD in allowed
        has_current_user = CURRENT_USER_PERSONAL_SPACE in allowed
        if not has_wildcard and not has_current_user:
            raise _denied("space", space_key)

        type_valid, resolved_type = self._normalize_space_type(space_type)
        if not type_valid:
            raise _denied("space", space_key)
        if resolved_type is not None and resolved_type != "personal":
            # Authoritative non-personal spaces are rejected before evaluating ~* or ~.
            raise _denied("space", space_key)

        if has_wildcard:
            if resolved_type is None:
                try:
                    fetched_type = self._resolve_space_type(space_key.strip())
                except _SCOPE_ERRORS as e:
                    logger.warning(
                        f"Could not resolve Confluence space {space_key!r}: {e}"
                    )
                    raise _denied("space", space_key) from e
                fetched_valid, resolved_type = self._normalize_space_type(fetched_type)
                if not fetched_valid or resolved_type != "personal":
                    raise _denied("space", space_key)
            return

        try:
            personal_key = resolve_current_user_personal_space_key(self)
        except _SCOPE_ERRORS as e:
            logger.warning(f"Could not resolve current user personal space: {e}")
            personal_key = None
        if personal_key and normalized == personal_key.strip().upper():
            return

        raise _denied("space", space_key)

    def ensure_space_allowed(self, space_key: object) -> None:
        """Raise ScopeViolationError if ``space_key`` is not allowlisted."""
        self._ensure_space_allowed(space_key)

    def ensure_content_allowed(self, content_id: object) -> None:
        """Resolve a page, blog post, attachment or comment ID and check it."""
        if self.allowed_spaces() is None:
            return
        if content_id is None or not str(content_id).strip():
            raise _denied("content", content_id)
        try:
            if self._uses_v2_for_scope():
                space_key, space_type = self._v2_content_space_info(content_id)
            else:
                space_key, space_type = self._v1_content_space_info(content_id)
        except _SCOPE_ERRORS as e:
            logger.warning(f"Could not resolve Confluence content {content_id!r}: {e}")
            raise _denied("content", content_id) from e
        with _denied_as("content", content_id):
            self._ensure_space_allowed(space_key, space_type=space_type)

    def ensure_space_id_allowed(self, space_id: object) -> None:
        """Resolve a numeric space ID (Cloud v2) and check its key."""
        if self.allowed_spaces() is None:
            return
        try:
            space_key, space_type = self._v2_space_info(space_id)
        except _SCOPE_ERRORS as e:
            logger.warning(f"Could not resolve Confluence space {space_id!r}: {e}")
            raise _denied("space", space_id) from e
        with _denied_as("space", space_id):
            self._ensure_space_allowed(space_key, space_type=space_type)

    def ensure_template_allowed(self, template_id: object) -> None:
        """Check a template's space; a template with no space must be global.

        A template is allowed when its response names an allowlisted space,
        or when it names no space and is listed among the global templates.
        """
        if self.allowed_spaces() is None or not self.config.is_cloud:
            # The template API is Cloud-only; the tool itself rejects DC.
            return
        base = f"{self._v1_rest_base_url()}/rest/api/template"
        try:
            data = self._scope_get(
                f"{base}/{path_segment(template_id)}", params={"expand": "space"}
            )
            if not isinstance(data, dict):
                raise ValueError("template response is not an object")
            space = data.get("space")
            if isinstance(space, dict) and space.get("key"):
                space_key = space["key"]
                space_type = space.get("type", _UNSET)
            elif space is None and "space" not in (data.get("_expandable") or {}):
                if not self._is_global_template(base, str(template_id).strip()):
                    raise ValueError("template has no space and is not global")
                return
            else:
                raise ValueError("template space could not be read")
        except _SCOPE_ERRORS as e:
            logger.warning(
                f"Could not resolve Confluence template {template_id!r}: {e}"
            )
            raise _denied("template", template_id) from e
        with _denied_as("template", template_id):
            self._ensure_space_allowed(space_key, space_type=space_type)

    def _is_global_template(self, base: str, template_id: str) -> bool:
        """Return True if ``template_id`` is in the global page template list."""
        page_size = 100
        for page in range(_MAX_TEMPLATE_PAGES):
            data = self._scope_get(
                f"{base}/page",
                params={"start": str(page * page_size), "limit": str(page_size)},
            )
            results = data.get("results") if isinstance(data, dict) else None
            if not isinstance(results, list):
                return False
            if any(
                isinstance(item, dict) and str(item.get("templateId")) == template_id
                for item in results
            ):
                return True
            if len(results) < page_size:
                return False
        return False
