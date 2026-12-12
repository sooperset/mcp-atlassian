"""Module for Jira Service Management customer request operations."""

import base64
import binascii
import logging
from typing import Any, NoReturn

from requests.exceptions import HTTPError

from ..models.jira import (
    JiraCustomerRequest,
    JiraCustomerRequestDetails,
    JiraPendingApproval,
    JiraPendingApprovalsResult,
    JiraRequestApproval,
    JiraRequestApprovalsResult,
    JiraRequestTypeField,
    JiraRequestTypeFieldsResult,
    JiraRequestTypesResult,
)
from ..utils.media import ATTACHMENT_MAX_BYTES
from ..utils.urls import path_segment
from .client import JiraClient
from .scope import allowed_project_keys

logger = logging.getLogger("mcp-jira")

APPROVAL_DECISIONS = ("approve", "decline")
DEFAULT_CUSTOMER_REQUEST_EXPAND = "participant,status,requestType"

# Server/Data Center has no approver filter on the public request list
# endpoint. The customer portal's "My approvals" page is built from the
# approvalListFilter model, which is used first; if it is unavailable, open
# requests the user reported or participates in are scanned instead.
PORTAL_MODELS_ENDPOINT = "rest/servicedesk/1/customer/models"
PENDING_APPROVALS_SCAN_LIMIT = 500
PENDING_APPROVALS_PAGE_SIZE = 50
PORTAL_FALLBACK_WARNING = (
    "The customer portal approval list is unavailable ({reason}); only open "
    "requests you reported or participate in were checked, so requests where "
    "you are only an approver may be missing."
)

_SERVICEDESK_ERROR_HINTS = {
    403: "the current user is not allowed to view this request or approval",
    404: "the request or approval does not exist or is not visible",
    412: "Jira rejected the experimental API opt-in for this endpoint",
}


class CustomerRequestsMixin(JiraClient):
    """Mixin for Jira Service Management customer request operations."""

    @staticmethod
    def _trace_prefix(
        service_desk_id: str,
        request_type_id: str,
        marker: str,
    ) -> str:
        """Build a stable prefix for tracing JSM customer request failures."""
        return (
            f"JSM_CUSTOMER_REQUEST_{marker} "
            f"service_desk_id={service_desk_id} request_type_id={request_type_id}"
        )

    @staticmethod
    def _get_servicedesk_headers(default_headers: dict[str, Any]) -> dict[str, Any]:
        """Return headers required for ServiceDesk API calls."""
        return {
            **default_headers,
            "X-ExperimentalApi": "opt-in",
        }

    @staticmethod
    def _is_missing_field_value(value: Any) -> bool:
        """Check whether a request field value should be treated as missing."""
        if value is None:
            return True
        if isinstance(value, str):
            return not value.strip()
        if isinstance(value, list | dict):
            return len(value) == 0
        return False

    @staticmethod
    def _describe_value_shape(value: Any) -> str:
        """Return a trace-friendly summary of a field value without logging content."""
        if isinstance(value, str):
            return f"str[len={len(value)}]"
        if isinstance(value, list):
            return f"list[len={len(value)}]"
        if isinstance(value, dict):
            keys = ",".join(sorted(str(key) for key in value.keys()))
            return f"dict[keys={keys}]"
        if value is None:
            return "none"
        return type(value).__name__

    @staticmethod
    def _shorten_error_text(error_text: str, max_length: int = 400) -> str:
        """Shorten a raw Jira error text for logs and tool responses."""
        normalized = " ".join(error_text.split())
        if len(normalized) <= max_length:
            return normalized
        return f"{normalized[: max_length - 3]}..."

    @staticmethod
    def _field_display_name(
        field_id: str,
        field_definition: JiraRequestTypeField | None,
    ) -> str:
        """Return a readable field name for trace messages."""
        if field_definition and field_definition.name:
            return field_definition.name
        return field_id

    @staticmethod
    def _is_select_like_field(field_definition: JiraRequestTypeField | None) -> bool:
        """Determine whether a field behaves like a select/dropdown."""
        if not field_definition or not field_definition.jira_schema:
            return False

        jira_schema = field_definition.jira_schema
        field_type = str(jira_schema.get("type", "")).lower()
        custom_type = str(jira_schema.get("custom", "")).lower()
        option_markers = ("select", "radiobutton", "checkbox")
        return field_type == "option" or any(
            marker in custom_type for marker in option_markers
        )

    @staticmethod
    def _normalize_array_value(value: Any) -> list[Any]:
        """Normalize a request field value to a list."""
        if isinstance(value, list):
            return value
        if isinstance(value, str):
            parts = [part.strip() for part in value.split(",") if part.strip()]
            return parts or [value]
        return [value]

    @staticmethod
    def _extract_option_candidates(value: Any) -> list[str]:
        """Extract candidate strings from raw option input."""
        if isinstance(value, dict):
            candidates: list[str] = []
            for key in ("id", "value", "label", "name"):
                candidate = value.get(key)
                if candidate is None:
                    continue
                candidate_text = str(candidate).strip()
                if candidate_text:
                    candidates.append(candidate_text)
            return candidates

        if isinstance(value, str | int | float):
            candidate_text = str(value).strip()
            return [candidate_text] if candidate_text else []

        return []

    @staticmethod
    def _build_select_payload(option: dict[str, Any]) -> dict[str, str] | None:
        """Build a canonical JSM payload for a matched select option."""
        option_id = option.get("id") or option.get("value")
        option_label = option.get("label") or option.get("name")

        if option_id is not None and str(option_id).strip():
            return {"id": str(option_id).strip()}
        if option_label is not None and str(option_label).strip():
            return {"value": str(option_label).strip()}
        return None

    def _match_select_option(
        self,
        field_definition: JiraRequestTypeField,
        value: Any,
    ) -> dict[str, str] | None:
        """Match a raw select value against request type metadata."""
        candidates = self._extract_option_candidates(value)
        if not candidates:
            return None

        for candidate in candidates:
            candidate_lower = candidate.lower()
            for option in field_definition.valid_values:
                if not isinstance(option, dict):
                    continue

                option_id = option.get("id") or option.get("value")
                option_value = option.get("value")
                option_label = option.get("label") or option.get("name")
                payload = self._build_select_payload(option)
                if payload is None:
                    continue

                if option_id is not None and candidate == str(option_id).strip():
                    return payload
                if (
                    option_id is not None
                    and candidate_lower == str(option_id).strip().lower()
                ):
                    return payload
                if option_value is not None and candidate == str(option_value).strip():
                    return payload
                if (
                    option_value is not None
                    and candidate_lower == str(option_value).strip().lower()
                ):
                    return payload
                if option_label is not None and candidate == str(option_label).strip():
                    return payload
                if (
                    option_label is not None
                    and candidate_lower == str(option_label).strip().lower()
                ):
                    return payload

        return None

    @staticmethod
    def _summarize_allowed_values(
        field_definition: JiraRequestTypeField,
        limit: int = 6,
    ) -> str:
        """Summarize the first few allowed values for trace messages."""
        values: list[str] = []
        for option in field_definition.valid_values[:limit]:
            if isinstance(option, dict):
                label = option.get("label") or option.get("name") or option.get("value")
                if label is not None:
                    values.append(str(label))
            elif option is not None:
                values.append(str(option))

        summary = ", ".join(values)
        if len(field_definition.valid_values) > limit:
            return f"{summary}, ..."
        return summary or "n/a"

    def _normalize_select_field_value(
        self,
        field_id: str,
        value: Any,
        field_definition: JiraRequestTypeField,
    ) -> Any:
        """Normalize a select-like field to a canonical JSM payload shape."""
        jira_schema = field_definition.jira_schema or {}
        if jira_schema.get("type") == "array":
            if not field_definition.valid_values:
                return self._normalize_array_value(value)

            normalized_values: list[dict[str, str]] = []
            for item in self._normalize_array_value(value):
                matched_payload = self._match_select_option(field_definition, item)
                if matched_payload is None:
                    field_name = self._field_display_name(field_id, field_definition)
                    message = (
                        "invalid select value for "
                        f"field '{field_name}' ({field_id}); "
                        f"provided_shape={self._describe_value_shape(item)}; "
                        f"allowed_values={self._summarize_allowed_values(field_definition)}"
                    )
                    raise ValueError(message)
                normalized_values.append(matched_payload)
            return normalized_values

        matched_payload = self._match_select_option(field_definition, value)
        if matched_payload is not None:
            return matched_payload

        if not field_definition.valid_values:
            return value

        field_name = self._field_display_name(field_id, field_definition)
        message = (
            "invalid select value for "
            f"field '{field_name}' ({field_id}); "
            f"provided_shape={self._describe_value_shape(value)}; "
            f"allowed_values={self._summarize_allowed_values(field_definition)}"
        )
        raise ValueError(message)

    def _format_request_field_value(
        self,
        field_id: str,
        value: Any,
        field_definition: JiraRequestTypeField | None,
    ) -> Any:
        """Format request field values for the JSM customer request API."""
        jira_schema = field_definition.jira_schema if field_definition else None
        if not jira_schema or field_definition is None:
            return value

        if self._is_select_like_field(field_definition):
            return self._normalize_select_field_value(
                field_id,
                value,
                field_definition,
            )

        if jira_schema.get("type") == "array":
            return self._normalize_array_value(value)

        return value

    @staticmethod
    def _extract_error_details(exception: Exception) -> tuple[int | None, str]:
        """Extract status code and readable error text from an exception."""
        response = exception.response if isinstance(exception, HTTPError) else None
        if response is None:
            return None, str(exception).strip() or type(exception).__name__

        raw_text = response.text.strip()
        try:
            data = response.json()
        except ValueError:
            return response.status_code, raw_text or str(exception).strip()

        if isinstance(data, dict):
            error_text = data.get("errorMessage")
            if not error_text and isinstance(data.get("errorMessages"), list):
                error_text = "; ".join(str(item) for item in data["errorMessages"])
            if not error_text and isinstance(data.get("errors"), dict):
                error_text = "; ".join(
                    f"{field}: {message}" for field, message in data["errors"].items()
                )
            if error_text:
                return response.status_code, str(error_text)

        return response.status_code, raw_text or str(exception).strip()

    def _log_request_error(
        self,
        service_desk_id: str,
        request_type_id: str,
        request_field_values: dict[str, Any],
        exception: Exception,
    ) -> str:
        """Log a trace-friendly JSM request error and return a compact message."""
        status_code, error_text = self._extract_error_details(exception)
        shortened_error = self._shorten_error_text(error_text)
        prefix = self._trace_prefix(
            service_desk_id,
            request_type_id,
            "HTTP_ERROR",
        )
        field_shapes = {
            field_id: self._describe_value_shape(value)
            for field_id, value in request_field_values.items()
        }
        if status_code is None:
            logger.error(
                "%s field_shapes=%s error=%s",
                prefix,
                field_shapes,
                shortened_error,
            )
            return f"{prefix}: {shortened_error}"

        logger.error(
            "%s status=%s field_shapes=%s error=%s",
            prefix,
            status_code,
            field_shapes,
            shortened_error,
        )
        return f"{prefix} status={status_code}: {shortened_error}"

    def _build_portal_url(
        self,
        response_data: dict[str, Any],
        service_desk_id: str,
    ) -> str:
        """Build an absolute portal URL from the API response."""
        links = response_data.get("_links")
        if isinstance(links, dict):
            web_link = links.get("web") or links.get("self")
            if isinstance(web_link, str) and web_link:
                if web_link.startswith("http://") or web_link.startswith("https://"):
                    return web_link
                return f"{self.config.url.rstrip('/')}{web_link}"

        issue_key = response_data.get("issueKey") or response_data.get("key")
        if issue_key:
            return (
                f"{self.config.url.rstrip('/')}/servicedesk/customer/portal/"
                f"{path_segment(service_desk_id)}/{path_segment(issue_key)}"
            )

        return ""

    @staticmethod
    def _should_retry_without_on_behalf(error_message: str) -> bool:
        """Decide whether an on-behalf failure should retry without that field."""
        normalized = error_message.lower()
        retry_markers = [
            "raiseonbehalfof",
            "raise_on_behalf_of",
            "on behalf",
            "unknown user",
            "user does not exist",
            "invalid customer",
            "customer account",
            "permission to raise",
            "raise requests on behalf",
        ]
        return any(marker in normalized for marker in retry_markers)

    def get_request_types(
        self,
        service_desk_id: str,
        start_at: int = 0,
        limit: int = 50,
    ) -> JiraRequestTypesResult:
        """Get request types for a Jira Service Management service desk."""
        if not service_desk_id or not service_desk_id.strip():
            raise ValueError("Service desk ID is required")
        if start_at < 0:
            raise ValueError("start_at must be >= 0")
        if limit < 1:
            raise ValueError("limit must be >= 1")

        response = self.jira.get(
            f"rest/servicedeskapi/servicedesk/{path_segment(service_desk_id)}/requesttype",
            params={"start": start_at, "limit": limit},
        )
        if not isinstance(response, dict):
            msg = (
                "Unexpected response type from request type list endpoint: "
                f"{type(response)}"
            )
            raise TypeError(msg)

        return JiraRequestTypesResult.from_api_response(
            response,
            service_desk_id=service_desk_id,
        )

    def get_request_type_fields(
        self,
        service_desk_id: str,
        request_type_id: str,
    ) -> JiraRequestTypeFieldsResult:
        """Get field definitions for a Jira Service Management request type."""
        if not service_desk_id or not service_desk_id.strip():
            raise ValueError("Service desk ID is required")
        if not request_type_id or not request_type_id.strip():
            raise ValueError("Request type ID is required")

        response = self.jira.get(
            "rest/servicedeskapi/servicedesk/"
            f"{path_segment(service_desk_id)}/requesttype/{path_segment(request_type_id)}/field"
        )
        if not isinstance(response, dict):
            msg = (
                "Unexpected response type from request type fields endpoint: "
                f"{type(response)}"
            )
            raise TypeError(msg)

        return JiraRequestTypeFieldsResult.from_api_response(
            response,
            service_desk_id=service_desk_id,
            request_type_id=request_type_id,
        )

    @staticmethod
    def _decode_attachment_file(file: Any) -> tuple[str, str, bytes]:
        """Decode a base64 attachment descriptor into upload-ready bytes.

        Args:
            file: A mapping with ``filename``, optional ``mime_type`` and
                base64-encoded ``base64`` content.

        Returns:
            A tuple of ``(filename, mime_type, content_bytes)``.

        Raises:
            ValueError: If the descriptor is malformed or the content is not
                valid base64.
        """
        if not isinstance(file, dict):
            raise ValueError("Each attachment must be an object")

        filename = file.get("filename")
        if not isinstance(filename, str) or not filename.strip():
            raise ValueError("Attachment filename is required")

        mime_type = file.get("mime_type") or "application/octet-stream"
        if not isinstance(mime_type, str) or not mime_type.strip():
            msg = f"Attachment '{filename}' mime_type must be a string"
            raise ValueError(msg)

        encoded = file.get("base64")
        if not isinstance(encoded, str) or not encoded.strip():
            msg = f"Attachment '{filename}' is missing base64 content"
            raise ValueError(msg)

        try:
            content = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError) as exc:
            msg = f"Attachment '{filename}' has invalid base64 content"
            raise ValueError(msg) from exc

        if not content:
            msg = f"Attachment '{filename}' is empty"
            raise ValueError(msg)
        if len(content) > ATTACHMENT_MAX_BYTES:
            msg = (
                f"Attachment '{filename}' exceeds the "
                f"{ATTACHMENT_MAX_BYTES // (1024 * 1024)} MiB inline limit"
            )
            raise ValueError(msg)

        return filename.strip(), mime_type.strip(), content

    def attach_temporary_files(
        self,
        service_desk_id: str,
        files: list[dict[str, Any]],
    ) -> list[str]:
        """Upload files to the ServiceDesk temporary attachment store.

        Args:
            service_desk_id: The service desk ID owning the attachments.
            files: A list of descriptors, each containing ``filename``,
                optional ``mime_type`` and base64-encoded ``base64`` content.

        Returns:
            A list of temporary attachment IDs returned by Jira.

        Raises:
            ValueError: If the service desk ID is missing or a descriptor is
                malformed.
        """
        if not service_desk_id or not service_desk_id.strip():
            raise ValueError("Service desk ID is required")
        if not files:
            return []

        multipart_files = []
        for file in files:
            filename, mime_type, content = self._decode_attachment_file(file)
            multipart_files.append(("file", (filename, content, mime_type)))

        headers = self._get_servicedesk_headers(self.jira.default_headers)
        headers["X-Atlassian-Token"] = "no-check"
        # Let requests set the multipart Content-Type (with boundary) itself.
        headers.pop("Content-Type", None)

        base_url = self.jira.url.rstrip("/")
        url = (
            f"{base_url}/rest/servicedeskapi/servicedesk/"
            f"{path_segment(service_desk_id)}/attachTemporaryFile"
        )

        response = self.jira._session.post(url, headers=headers, files=multipart_files)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            msg = "Unexpected response type from temporary attachment API"
            raise TypeError(msg)

        temporary_attachments = data.get("temporaryAttachments")
        if not isinstance(temporary_attachments, list):
            msg = "Temporary attachment API did not return an attachment list"
            raise TypeError(msg)

        temporary_ids = [
            str(item["temporaryAttachmentId"])
            for item in temporary_attachments
            if isinstance(item, dict) and item.get("temporaryAttachmentId")
        ]
        if len(temporary_ids) != len(files):
            msg = (
                "Temporary attachment API did not return an ID for every uploaded file"
            )
            raise ValueError(msg)
        return temporary_ids

    def _attach_files_to_request(
        self,
        issue_key: str,
        temporary_attachment_ids: list[str],
        *,
        public: bool = True,
    ) -> None:
        """Attach previously uploaded temporary files to a customer request.

        Args:
            issue_key: The created request issue key.
            temporary_attachment_ids: Temporary attachment IDs to attach.
            public: Whether the attachments are visible to the customer.

        Raises:
            TypeError: If the ServiceDesk attachment API returns an unexpected
                response type.
        """
        if not issue_key or not temporary_attachment_ids:
            return

        headers = self._get_servicedesk_headers(self.jira.default_headers)
        payload: dict[str, Any] = {
            "temporaryAttachmentIds": temporary_attachment_ids,
            "public": public,
        }
        endpoint = f"rest/servicedeskapi/request/{path_segment(issue_key)}/attachment"
        response = self.jira.post(endpoint, data=payload, headers=headers)
        if not isinstance(response, dict):
            msg = (
                "Unexpected return value type from "
                f"ServiceDesk attachment API: {type(response)}"
            )
            logger.error(msg)
            raise TypeError(msg)

    def _process_request_attachments(
        self,
        service_desk_id: str,
        request_type_id: str,
        issue_key: str,
        attachments: list[dict[str, Any]],
        warnings: list[str],
    ) -> None:
        """Upload and attach files to a created request, recording warnings.

        Attachment failures never break a successfully created request; they
        are logged and appended to ``warnings`` instead.
        """
        if not attachments:
            return

        if not issue_key:
            prefix = self._trace_prefix(
                service_desk_id,
                request_type_id,
                "ATTACH_SKIPPED",
            )
            warnings.append(f"{prefix}: missing issue key for attachments")
            return

        try:
            temporary_ids = self.attach_temporary_files(service_desk_id, attachments)
            self._attach_files_to_request(issue_key, temporary_ids)
        except Exception as exc:  # noqa: BLE001
            status_code, error_text = self._extract_error_details(exc)
            shortened_error = self._shorten_error_text(error_text)
            prefix = self._trace_prefix(
                service_desk_id,
                request_type_id,
                "ATTACH_ERROR",
            )
            logger.error(
                "%s issue_key=%s file_count=%s status=%s error=%s",
                prefix,
                issue_key,
                len(attachments),
                status_code,
                shortened_error,
            )
            warnings.append(
                f"{prefix} issue_key={issue_key} "
                f"status={status_code}: {shortened_error}"
            )

    def create_customer_request(
        self,
        service_desk_id: str,
        request_type_id: str,
        request_field_values: dict[str, Any],
        raise_on_behalf_of: str | None = None,
        request_participants: list[str] | None = None,
        attachments: list[dict[str, Any]] | None = None,
        *,
        strict_on_behalf: bool = False,
    ) -> JiraCustomerRequest:
        """Create a Jira Service Management customer request."""
        if not service_desk_id or not service_desk_id.strip():
            raise ValueError("Service desk ID is required")
        if not request_type_id or not request_type_id.strip():
            raise ValueError("Request type ID is required")
        if not isinstance(request_field_values, dict):
            raise ValueError("request_field_values must be a dictionary")
        if attachments:
            for attachment in attachments:
                self._decode_attachment_file(attachment)

        fields_result = self.get_request_type_fields(
            service_desk_id=service_desk_id,
            request_type_id=request_type_id,
        )
        field_definitions = {
            field.field_id: field for field in fields_result.fields if field.field_id
        }

        missing_required_fields = [
            f"{self._field_display_name(field.field_id, field)} ({field.field_id})"
            for field in fields_result.fields
            if field.field_id
            and field.required
            and field.visible is not False
            and self._is_missing_field_value(request_field_values.get(field.field_id))
        ]
        if missing_required_fields:
            missing_fields = ", ".join(missing_required_fields)
            prefix = self._trace_prefix(
                service_desk_id,
                request_type_id,
                "MISSING_REQUIRED_FIELDS",
            )
            message = f"{prefix}: {missing_fields}"
            raise ValueError(message)

        formatted_field_values: dict[str, Any] = {}
        for field_id, value in request_field_values.items():
            field_definition = field_definitions.get(field_id)
            if self._is_missing_field_value(value):
                continue

            try:
                formatted_field_values[field_id] = self._format_request_field_value(
                    field_id,
                    value,
                    field_definition,
                )
            except ValueError as exc:
                prefix = self._trace_prefix(
                    service_desk_id,
                    request_type_id,
                    "FIELD_ERROR",
                )
                message = f"{prefix} field_id={field_id}: {exc}"
                raise ValueError(message) from exc

        payload: dict[str, Any] = {
            "serviceDeskId": str(service_desk_id),
            "requestTypeId": str(request_type_id),
            "requestFieldValues": formatted_field_values,
        }
        if raise_on_behalf_of:
            payload["raiseOnBehalfOf"] = raise_on_behalf_of
        if request_participants:
            payload["requestParticipants"] = request_participants

        headers = self._get_servicedesk_headers(self.jira.default_headers)
        endpoint = "rest/servicedeskapi/request"
        warnings: list[str] = []

        try:
            response = self.jira.post(endpoint, data=payload, headers=headers)
            if not isinstance(response, dict):
                msg = (
                    "Unexpected return value type from "
                    f"ServiceDesk request create API: {type(response)}"
                )
                logger.error(msg)
                raise TypeError(msg)

            if attachments:
                issue_key = response.get("issueKey") or response.get("key") or ""
                self._process_request_attachments(
                    service_desk_id,
                    request_type_id,
                    str(issue_key),
                    attachments,
                    warnings,
                )

            return JiraCustomerRequest.from_api_response(
                response,
                portal_url=self._build_portal_url(response, service_desk_id),
                created_mode=(
                    "created_on_behalf_of" if raise_on_behalf_of else "created_direct"
                ),
                on_behalf_user=raise_on_behalf_of,
                request_participants=request_participants or [],
                warnings=warnings,
            )
        except Exception as e:
            error_message = self._log_request_error(
                service_desk_id,
                request_type_id,
                formatted_field_values,
                e,
            )
            if (
                raise_on_behalf_of
                and not strict_on_behalf
                and isinstance(e, HTTPError)
                and e.response is not None
                and e.response.status_code in {400, 403}
                and self._should_retry_without_on_behalf(error_message)
            ):
                fallback_payload = {
                    key: value
                    for key, value in payload.items()
                    if key != "raiseOnBehalfOf"
                }
                prefix = self._trace_prefix(
                    service_desk_id,
                    request_type_id,
                    "ON_BEHALF_FALLBACK",
                )
                warning_message = (
                    f"{prefix} "
                    f"raise_on_behalf_of='{raise_on_behalf_of}': {error_message}"
                )
                warnings.append(warning_message)
                try:
                    response = self.jira.post(
                        endpoint,
                        data=fallback_payload,
                        headers=headers,
                    )
                    if not isinstance(response, dict):
                        msg = (
                            "Unexpected return value type from "
                            f"ServiceDesk request create API: {type(response)}"
                        )
                        logger.error(msg)
                        raise TypeError(msg)
                except Exception as fallback_error:
                    fallback_message = self._log_request_error(
                        service_desk_id,
                        request_type_id,
                        formatted_field_values,
                        fallback_error,
                    )
                    message = f"{error_message}; fallback_failed: {fallback_message}"
                    raise ValueError(message) from fallback_error

                if attachments:
                    issue_key = response.get("issueKey") or response.get("key") or ""
                    self._process_request_attachments(
                        service_desk_id,
                        request_type_id,
                        str(issue_key),
                        attachments,
                        warnings,
                    )

                return JiraCustomerRequest.from_api_response(
                    response,
                    portal_url=self._build_portal_url(response, service_desk_id),
                    created_mode="created_as_agent_fallback",
                    on_behalf_user=raise_on_behalf_of,
                    request_participants=request_participants or [],
                    warnings=warnings,
                )

            raise ValueError(error_message) from e

    def _get_servicedesk_json(
        self,
        endpoint: str,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """GET a Service Management endpoint with the experimental opt-in."""
        headers = self._get_servicedesk_headers(self.jira.default_headers)
        response = self.jira.get(endpoint, params=params, headers=headers)
        if not isinstance(response, dict):
            msg = f"Unexpected response type from {endpoint}: {type(response)}"
            raise TypeError(msg)
        return response

    def _raise_servicedesk_error(
        self,
        exception: Exception,
        action: str,
        issue_key: str,
    ) -> NoReturn:
        """Raise a readable error for a failed Service Management request call."""
        status_code, error_text = self._extract_error_details(exception)
        shortened_error = self._shorten_error_text(error_text)
        message = f"Failed to {action} for {issue_key}"
        if status_code is not None:
            message += f" (HTTP {status_code})"
            hint = _SERVICEDESK_ERROR_HINTS.get(status_code)
            if hint:
                message += f": {hint}"
        message += f". Jira response: {shortened_error}"
        logger.error(message)
        raise ValueError(message) from exception

    @staticmethod
    def _require_issue_key(issue_key: str) -> str:
        """Validate and normalize a request issue key."""
        if not issue_key or not issue_key.strip():
            raise ValueError("Issue key is required")
        return issue_key.strip()

    def get_customer_request(
        self,
        issue_key: str,
        expand: str | None = DEFAULT_CUSTOMER_REQUEST_EXPAND,
    ) -> JiraCustomerRequestDetails:
        """Get a customer request through the Service Management portal API.

        The portal API returns requests visible to customers, participants and
        approvers, including requests the standard issue API rejects with 403
        because the user lacks the Browse Projects permission.

        Args:
            issue_key: Request issue key (e.g. 'PROJ-123').
            expand: Comma-separated expand values, such as
                'participant,status,requestType'.

        Returns:
            JiraCustomerRequestDetails with compact request data.

        Raises:
            ValueError: If the key is missing or Jira rejects the request.
        """
        issue_key = self._require_issue_key(issue_key)
        params = {"expand": expand} if expand else None
        try:
            response = self._get_servicedesk_json(
                f"rest/servicedeskapi/request/{issue_key}", params=params
            )
        except HTTPError as e:
            self._raise_servicedesk_error(e, "get customer request", issue_key)
        return JiraCustomerRequestDetails.from_api_response(response)

    def get_request_approvals(
        self,
        issue_key: str,
        start_at: int = 0,
        limit: int = 50,
    ) -> JiraRequestApprovalsResult:
        """Get the approvals of a customer request.

        Args:
            issue_key: Request issue key (e.g. 'PROJ-123').
            start_at: Starting index for pagination.
            limit: Maximum number of approvals to return.

        Returns:
            JiraRequestApprovalsResult with approvals and pagination metadata.

        Raises:
            ValueError: If arguments are invalid or Jira rejects the request.
        """
        issue_key = self._require_issue_key(issue_key)
        if start_at < 0:
            raise ValueError("start_at must be >= 0")
        if limit < 1:
            raise ValueError("limit must be >= 1")

        try:
            response = self._get_servicedesk_json(
                f"rest/servicedeskapi/request/{issue_key}/approval",
                params={"start": start_at, "limit": limit},
            )
        except HTTPError as e:
            self._raise_servicedesk_error(e, "get approvals", issue_key)
        return JiraRequestApprovalsResult.from_api_response(
            response, issue_key=issue_key
        )

    def _get_answerable_approvals(self, issue_key: str) -> list[JiraRequestApproval]:
        """Return pending approvals the current user can answer on a request."""
        approvals: list[JiraRequestApproval] = []
        start = 0
        while True:
            result = self.get_request_approvals(issue_key, start_at=start)
            approvals.extend(
                approval
                for approval in result.approvals
                if approval.is_pending and approval.can_answer_approval
            )
            if result.is_last_page or not result.approvals:
                return approvals
            start += len(result.approvals)

    def _pending_request_in_scope(self, issue_key: str) -> bool:
        """Return True when ``issue_key`` lies inside JIRA_PROJECTS_FILTER.

        Both list sources return the request's current key, so its project
        prefix names the project the request is in now.
        """
        allowed = allowed_project_keys(self.config)
        if allowed is None:
            return True
        project_key, _, number = issue_key.strip().rpartition("-")
        return bool(number) and project_key.upper() in allowed

    def _list_customer_requests(
        self,
        params: dict[str, Any],
        start: int,
        limit: int,
    ) -> dict[str, Any]:
        """Fetch one page of the customer request list endpoint."""
        return self._get_servicedesk_json(
            "rest/servicedeskapi/request",
            params={**params, "start": start, "limit": limit},
        )

    def get_my_pending_approvals(
        self,
        start_at: int = 0,
        limit: int = 20,
    ) -> JiraPendingApprovalsResult:
        """List customer requests awaiting the current user's approval decision.

        On Cloud this uses the native ``requestOwnership=APPROVER`` and
        ``approvalStatus=MY_PENDING_APPROVAL`` filters. Server/Data Center does
        not support the approver filter, so the customer portal's approval
        list (the ``approvalListFilter`` model behind "My approvals") is used,
        falling back to scanning open requests with a warning. Every request
        is confirmed through the public approval endpoint. Requests outside
        ``JIRA_PROJECTS_FILTER`` are skipped. In all cases
        ``start_at`` is an offset into the underlying list; pass
        ``next_start`` from a previous result to continue.

        Args:
            start_at: Offset into the underlying request list.
            limit: Maximum number of requests to return.

        Returns:
            JiraPendingApprovalsResult with requests and their answerable
            approval IDs.

        Raises:
            ValueError: If arguments are invalid.
        """
        if start_at < 0:
            raise ValueError("start_at must be >= 0")
        if limit < 1:
            raise ValueError("limit must be >= 1")

        if self.config.is_cloud:
            return self._get_pending_approvals_cloud(start_at, limit)

        try:
            return self._get_pending_approvals_portal(start_at, limit)
        except (HTTPError, TypeError, ValueError) as e:
            status_code, error_text = self._extract_error_details(e)
            reason = (
                f"HTTP {status_code}"
                if status_code is not None
                else self._shorten_error_text(error_text, max_length=120)
            )
            logger.warning("Portal approval list unavailable: %s", reason)
            result = self._get_pending_approvals_server(start_at, limit)
            result.warnings.append(PORTAL_FALLBACK_WARNING.format(reason=reason))
            return result

    def _get_portal_pending_approval_page(
        self, page: int
    ) -> tuple[list[str], int, int]:
        """Fetch one page of the portal "My approvals" list.

        Args:
            page: 1-based page number.

        Returns:
            A tuple of (issue keys, total pages, results per page).

        Raises:
            TypeError: If the portal response does not have the expected shape.
        """
        headers = {**self.jira.default_headers, "X-Atlassian-Token": "no-check"}
        response = self.jira.post(
            PORTAL_MODELS_ENDPOINT,
            data={
                "models": ["approvalListFilter"],
                "options": {
                    "approvalListFilter": {
                        "approvalFilterValue": "myPending",
                        "selectedPage": page,
                    }
                },
            },
            headers=headers,
        )
        model = (
            response.get("approvalListFilter") if isinstance(response, dict) else None
        )
        if not isinstance(model, dict) or not isinstance(model.get("requests"), list):
            msg = "unexpected approvalListFilter response"
            raise TypeError(msg)
        if model.get("approvalFilterValue") not in (None, "myPending"):
            msg = "approvalListFilter ignored the myPending filter"
            raise TypeError(msg)
        selected_page = model.get("selectedPage", page)
        if str(selected_page) != str(page):
            return [], page - 1, len(model["requests"])

        keys: list[str] = []
        for item in model["requests"]:
            if not isinstance(item, dict):
                continue
            key = item.get("key") or item.get("issueKey")
            if key:
                keys.append(str(key))
        try:
            total_pages = int(model.get("totalPages", page))
        except (TypeError, ValueError):
            total_pages = page
        try:
            per_page = int(model.get("resultsPerPage") or len(keys) or 1)
        except (TypeError, ValueError):
            per_page = len(keys) or 1
        return keys, total_pages, per_page

    def _get_pending_approvals_portal(
        self, start_at: int, limit: int
    ) -> JiraPendingApprovalsResult:
        """List pending approvals on Server/Data Center from the portal list."""
        keys, total_pages, per_page = self._get_portal_pending_approval_page(1)
        page = start_at // per_page + 1
        skip = start_at % per_page
        if page > 1:
            keys, total_pages, _ = self._get_portal_pending_approval_page(page)

        requests: list[JiraPendingApproval] = []
        offset = start_at
        while True:
            for key in keys[skip:]:
                offset += 1
                if not self._pending_request_in_scope(key):
                    continue
                try:
                    approvals = self._get_answerable_approvals(key)
                    request = (
                        self.get_customer_request(key, expand="requestType")
                        if approvals
                        else None
                    )
                except ValueError as e:
                    logger.debug("Skipping approvals for %s: %s", key, str(e))
                    continue
                if request is not None:
                    requests.append(
                        JiraPendingApproval(request=request, approvals=approvals)
                    )
                if len(requests) >= limit:
                    return JiraPendingApprovalsResult(
                        start=start_at,
                        limit=limit,
                        next_start=offset,
                        is_last_page=False,
                        requests=requests,
                    )
            skip = 0
            if page >= total_pages or not keys:
                return JiraPendingApprovalsResult(
                    start=start_at,
                    limit=limit,
                    is_last_page=True,
                    requests=requests,
                )
            page += 1
            keys, total_pages, _ = self._get_portal_pending_approval_page(page)

    def _get_pending_approvals_cloud(
        self, start_at: int, limit: int
    ) -> JiraPendingApprovalsResult:
        """List pending approvals with the Cloud approver filters."""
        page = self._list_customer_requests(
            {
                "requestOwnership": "APPROVER",
                "approvalStatus": "MY_PENDING_APPROVAL",
                "expand": "requestType",
            },
            start_at,
            limit,
        )
        values = [item for item in page.get("values", []) if isinstance(item, dict)]
        requests: list[JiraPendingApproval] = []
        for raw_request in values:
            request = JiraCustomerRequestDetails.from_api_response(raw_request)
            if not self._pending_request_in_scope(request.issue_key):
                continue
            approvals = self._get_answerable_approvals(request.issue_key)
            if approvals:
                requests.append(
                    JiraPendingApproval(request=request, approvals=approvals)
                )

        is_last_page = bool(page.get("isLastPage", True)) or not values
        return JiraPendingApprovalsResult(
            start=start_at,
            limit=limit,
            next_start=None if is_last_page else start_at + len(values),
            is_last_page=is_last_page,
            requests=requests,
        )

    def _get_pending_approvals_server(
        self, start_at: int, limit: int
    ) -> JiraPendingApprovalsResult:
        """List pending approvals on Server/Data Center by scanning open requests.

        Only requests the user reported or participates in are visible here,
        so this is a fallback for when the portal approval list is unavailable.
        """
        requests: list[JiraPendingApproval] = []
        offset = start_at
        scanned = 0
        while True:
            page = self._list_customer_requests(
                {
                    "requestOwnership": "ALL_REQUESTS",
                    "requestStatus": "OPEN_REQUESTS",
                    "expand": "requestType",
                },
                offset,
                PENDING_APPROVALS_PAGE_SIZE,
            )
            values = [item for item in page.get("values", []) if isinstance(item, dict)]
            for raw_request in values:
                offset += 1
                scanned += 1
                request = JiraCustomerRequestDetails.from_api_response(raw_request)
                if not self._pending_request_in_scope(request.issue_key):
                    continue
                try:
                    approvals = self._get_answerable_approvals(request.issue_key)
                except ValueError as e:
                    logger.debug(
                        "Skipping approvals for %s: %s", request.issue_key, str(e)
                    )
                    continue
                if approvals:
                    requests.append(
                        JiraPendingApproval(request=request, approvals=approvals)
                    )
                if len(requests) >= limit or scanned >= PENDING_APPROVALS_SCAN_LIMIT:
                    return JiraPendingApprovalsResult(
                        start=start_at,
                        limit=limit,
                        next_start=offset,
                        is_last_page=False,
                        requests=requests,
                    )

            if page.get("isLastPage", True) or not values:
                return JiraPendingApprovalsResult(
                    start=start_at,
                    limit=limit,
                    is_last_page=True,
                    requests=requests,
                )

    def answer_approval(
        self,
        issue_key: str,
        approval_id: str,
        decision: str,
    ) -> JiraRequestApproval:
        """Approve or decline a pending approval on a customer request.

        The approval is read first so that already decided approvals and
        approvals the user cannot answer fail before anything is submitted.

        Args:
            issue_key: Request issue key (e.g. 'PROJ-123').
            approval_id: Approval ID from the request approvals.
            decision: 'approve' or 'decline'.

        Returns:
            The updated JiraRequestApproval.

        Raises:
            ValueError: If arguments are invalid, the approval cannot be
                answered, or Jira rejects the decision.
        """
        issue_key = self._require_issue_key(issue_key)
        if not approval_id or not str(approval_id).strip():
            raise ValueError("Approval ID is required")
        approval_id = str(approval_id).strip()
        normalized_decision = (decision or "").strip().lower()
        if normalized_decision not in APPROVAL_DECISIONS:
            msg = (
                f"Invalid decision '{decision}'. "
                f"Expected one of: {', '.join(APPROVAL_DECISIONS)}"
            )
            raise ValueError(msg)

        endpoint = f"rest/servicedeskapi/request/{issue_key}/approval/{approval_id}"
        try:
            current = JiraRequestApproval.from_api_response(
                self._get_servicedesk_json(endpoint)
            )
        except HTTPError as e:
            self._raise_servicedesk_error(e, f"get approval {approval_id}", issue_key)

        if not current.is_pending:
            msg = (
                f"Approval {approval_id} on {issue_key} is already decided "
                f"(final decision: {current.final_decision or 'unknown'})"
            )
            raise ValueError(msg)
        if not current.can_answer_approval:
            msg = (
                f"The current user cannot answer approval {approval_id} on "
                f"{issue_key} (canAnswerApproval=false)"
            )
            raise ValueError(msg)

        headers = self._get_servicedesk_headers(self.jira.default_headers)
        try:
            response = self.jira.post(
                endpoint,
                data={"decision": normalized_decision},
                headers=headers,
            )
        except HTTPError as e:
            self._raise_servicedesk_error(
                e, f"answer approval {approval_id}", issue_key
            )
        if not isinstance(response, dict):
            msg = (
                "Unexpected return value type from "
                f"ServiceDesk approval API: {type(response)}"
            )
            raise TypeError(msg)
        return JiraRequestApproval.from_api_response(response)
