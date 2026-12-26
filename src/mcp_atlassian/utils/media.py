"""Shared media type detection and attachment download utilities."""

import base64
import codecs
import logging
import mimetypes
import struct
from collections.abc import Callable
from email.message import Message
from typing import Any

logger = logging.getLogger(__name__)

# Maximum attachment size for inline download (50 MB).
# Used by both Jira and Confluence server tools to gate in-memory transfers.
ATTACHMENT_MAX_BYTES: int = 50 * 1024 * 1024

# Total attachment bytes one tool call may hold in memory across all the
# attachments it returns inline (see AttachmentBudget).
ATTACHMENT_CALL_MAX_BYTES: int = ATTACHMENT_MAX_BYTES

_IMAGE_MIME_TYPES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "image/svg+xml",
        "image/bmp",
    }
)

# MIME types that carry no reliable information about the actual file type,
# so detection falls back to the filename extension. "multipart/form-data" is
# what Jira Service Management reports for attachments uploaded through the
# customer portal, which is the usual source of screenshots on support tickets.
_AMBIGUOUS_MIME_TYPES = frozenset(
    {
        "application/octet-stream",
        "application/binary",
        "multipart/form-data",
    }
)

_IMAGE_EXTENSIONS = frozenset(
    {".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".bmp"}
)

_TEXT_APPLICATION_TYPES = frozenset(
    {"application/json", "application/xml", "application/yaml", "application/x-yaml"}
)
_TEXT_EXTENSIONS = (
    ".csv",
    ".htm",
    ".html",
    ".java",
    ".json",
    ".log",
    ".markdown",
    ".md",
    ".tsv",
    ".txt",
    ".xml",
    ".yaml",
    ".yml",
)


def guess_attachment_type(filename: str) -> str:
    """Guess the MIME type when the API supplied none."""
    # Windows registry entries can override the standard ZIP media type.
    if filename.lower().endswith(".zip"):
        return "application/zip"
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


def is_image_attachment(
    media_type: str | None, filename: str | None
) -> tuple[bool, str]:
    """Detect whether an attachment is an image.

    Uses two-tier detection: explicit MIME type check, then filename
    extension fallback for ambiguous or missing MIME types.

    Args:
        media_type: The MIME type reported by the API.
        filename: The attachment filename.

    Returns:
        Tuple of (is_image, resolved_mime_type).
    """
    if media_type and media_type in _IMAGE_MIME_TYPES:
        return True, media_type

    if (media_type in _AMBIGUOUS_MIME_TYPES or media_type is None) and filename:
        ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if ext in _IMAGE_EXTENSIONS:
            guessed = mimetypes.guess_type(filename)[0] or "image/png"
            return True, guessed

    return False, media_type or "application/octet-stream"


def decode_text_attachment(
    data: bytes, media_type: str | None, filename: str
) -> str | None:
    """Decode a known text attachment as UTF-8 or ASCII.

    Args:
        data: Raw attachment bytes.
        media_type: The MIME type reported by the API, including any parameters.
        filename: The filename used when the MIME type is missing or generic.

    Returns:
        Decoded text, or None if the file should be returned as bytes.
    """
    media_type = media_type or ""
    mime, separator, _ = media_type.partition(";")
    mime = mime.strip().lower()
    if not mime or mime in _AMBIGUOUS_MIME_TYPES:
        is_text = filename.lower().endswith(_TEXT_EXTENSIONS)
    else:
        is_text = (
            mime.startswith("text/")
            or mime in _TEXT_APPLICATION_TYPES
            or (
                mime.startswith("application/")
                and mime.endswith(("+json", "+xml", "+yaml"))
            )
        )
    if not is_text or b"\x00" in data:
        return None

    charset = "utf-8"
    if separator:
        header = Message()
        header["Content-Type"] = media_type
        charset = header.get_content_charset() or charset

    try:
        encoding = codecs.lookup(charset).name
        if encoding not in ("utf-8", "ascii"):
            return None
        return data.decode(encoding)
    except (LookupError, ValueError):
        return None


class AttachmentTooLargeError(Exception):
    """A streamed attachment body passed the size limit before it ended."""

    def __init__(self, bytes_read: int, max_bytes: int) -> None:
        super().__init__(
            f"Attachment body passed the {max_bytes} byte limit "
            f"after {bytes_read} bytes; stopped reading"
        )
        self.bytes_read = bytes_read
        self.max_bytes = max_bytes


class AttachmentBudget:
    """The attachment bytes one tool call may still hold in memory.

    A tool that returns several attachments inline creates one budget, checks
    each attachment with :meth:`refusal` before and after fetching it, and
    :meth:`spend` s the bytes it keeps. Attachments past the budget are
    reported instead of fetched, so one call holds at most
    ``ATTACHMENT_CALL_MAX_BYTES`` however many attachments there are.
    """

    def __init__(self) -> None:
        self.total = ATTACHMENT_CALL_MAX_BYTES
        self.remaining = self.total

    def refusal(self, size: int | None) -> str | None:
        """Return why *size* bytes cannot be kept, or None if they can."""
        if size is None or size <= self.remaining:
            return None
        limit = f"the {self.total // (1024 * 1024)} MB inline limit"
        if self.remaining < self.total:
            limit = f"the {self.remaining} bytes left of {limit} for one call"
        return f"{size} bytes which exceeds {limit}."

    def spend(self, size: int) -> None:
        """Record that *size* bytes are kept."""
        self.remaining -= size


def read_capped(response: Any, max_bytes: int) -> bytes:
    """Read a streamed response body, giving up once it passes ``max_bytes``.

    Attachment metadata is checked before a download, but the body can be
    larger than the metadata says. Stopping here bounds memory use by the
    limit instead of by what the upstream sends.

    Raises:
        AttachmentTooLargeError: The body is larger than ``max_bytes``.
    """
    chunks: list[bytes] = []
    total = 0
    for chunk in response.iter_content(chunk_size=8192):
        total += len(chunk)
        if total > max_bytes:
            raise AttachmentTooLargeError(total, max_bytes)
        chunks.append(chunk)
    return b"".join(chunks)


def get_image_dimensions(data: bytes) -> tuple[int, int] | None:
    """Read the pixel dimensions of an image from its header bytes.

    Pure-stdlib header parsing (no Pillow dependency) for the formats Jira
    renders inline: PNG, GIF, JPEG, BMP, and WebP. Jira Cloud needs
    ``width``/``height`` on an inline ``mediaSingle`` node for the image to
    render, so these are derived from the raw bytes before upload.

    Args:
        data: The raw image bytes.

    Returns:
        A ``(width, height)`` tuple in pixels, or None if the format is
        unrecognised or the header is too short/corrupt to parse.
    """
    if not data or len(data) < 24:
        return None

    try:
        # PNG: 8-byte signature, then IHDR with width/height as BE uint32.
        if data[:8] == b"\x89PNG\r\n\x1a\n":
            width, height = struct.unpack(">II", data[16:24])
            return int(width), int(height)

        # GIF: 'GIF87a'/'GIF89a', logical screen size as LE uint16.
        if data[:6] in (b"GIF87a", b"GIF89a"):
            width, height = struct.unpack("<HH", data[6:10])
            return int(width), int(height)

        # BMP: 'BM', BITMAPINFOHEADER width/height as LE int32. Height is
        # negative for a top-down bitmap, so take the magnitude.
        if data[:2] == b"BM":
            # The legacy BITMAPCOREHEADER (size 12) stores 16-bit dimensions
            # instead, so read the DIB header size before unpacking.
            if struct.unpack("<I", data[14:18])[0] == 12:
                width, height = struct.unpack("<hh", data[18:22])
            else:
                width, height = struct.unpack("<ii", data[18:26])
            return int(width), abs(int(height))

        # WebP: 'RIFF'....'WEBP' followed by a VP8/VP8L/VP8X chunk.
        if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
            return _webp_dimensions(data)

        # JPEG: scan for a Start-Of-Frame (SOFn) marker.
        if data[:2] == b"\xff\xd8":
            return _jpeg_dimensions(data)
    except (struct.error, IndexError, ValueError):
        return None

    return None


def _webp_dimensions(data: bytes) -> tuple[int, int] | None:
    """Extract dimensions from the VP8/VP8L/VP8X chunk of a WebP file."""
    chunk = data[12:16]
    if chunk == b"VP8 " and len(data) >= 30:
        width = struct.unpack("<H", data[26:28])[0] & 0x3FFF
        height = struct.unpack("<H", data[28:30])[0] & 0x3FFF
        return int(width), int(height)
    if chunk == b"VP8L" and len(data) >= 25:
        bits = struct.unpack("<I", data[21:25])[0]
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        return int(width), int(height)
    if chunk == b"VP8X" and len(data) >= 30:
        width = int.from_bytes(data[24:27], "little") + 1
        height = int.from_bytes(data[27:30], "little") + 1
        return int(width), int(height)
    return None


def _jpeg_dimensions(data: bytes) -> tuple[int, int] | None:
    """Extract dimensions from a JPEG by walking its marker segments."""
    # SOF markers carry the frame size. SOF4 (0xC4), SOF8 (0xC8) and SOF12
    # (0xCC) are DHT/JPG/DAC tables rather than frame headers, so they are
    # deliberately absent here.
    sof_markers = frozenset(
        {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}
    )
    pos = 2
    size = len(data)
    while pos + 1 < size:
        if data[pos] != 0xFF:
            pos += 1
            continue
        marker = data[pos + 1]
        # Any number of 0xFF fill bytes may precede a marker id. Step over one
        # and re-examine, rather than mistaking the fill byte for the marker
        # and then reading a segment length out of the real marker's bytes.
        if marker == 0xFF:
            pos += 1
            continue
        pos += 2
        # Padding bytes / markers without a length payload.
        if marker in (0xD8, 0xD9) or 0xD0 <= marker <= 0xD7 or marker == 0x01:
            continue
        if pos + 2 > size:
            break
        seg_len = struct.unpack(">H", data[pos : pos + 2])[0]
        if marker in sof_markers:
            if pos + 7 > size:
                break
            height, width = struct.unpack(">HH", data[pos + 3 : pos + 7])
            return int(width), int(height)
        if seg_len < 2:
            break
        pos += seg_len
    return None


def fetch_and_encode_attachment(
    fetch_fn: Callable[[str], bytes | None],
    url: str,
    filename: str,
    mime_type: str | None = None,
    max_bytes: int = ATTACHMENT_MAX_BYTES,
) -> tuple[str | None, str | None, int]:
    """Fetch and base64-encode an attachment.

    Handles size-limit checks, fetching, encoding, and MIME type
    resolution in one place.

    Args:
        fetch_fn: Callable that takes a URL and returns raw bytes,
            or None on failure.
        url: The URL to fetch the attachment from.
        filename: The filename for MIME type detection fallback.
        mime_type: Explicit MIME type. When None the type is guessed
            from *filename* with ``application/octet-stream`` as the
            fallback.
        max_bytes: Maximum allowed file size in bytes.

    Returns:
        A 3-tuple ``(base64_data, resolved_mime_type, fetched_bytes)``.

        On success all three fields are populated.  On failure the
        first two are ``None`` and *fetched_bytes* distinguishes
        the failure mode:

        * ``fetched_bytes == 0`` -- fetch returned ``None`` or raised
          an exception other than ``AttachmentTooLargeError``.
        * ``fetched_bytes > 0``  -- the attachment is too large: the
          whole body was received and is larger than *max_bytes*, or
          ``fetch_fn`` stopped at its own limit and raised
          ``AttachmentTooLargeError``. The value is the number of
          bytes received.
    """
    try:
        data_bytes = fetch_fn(url)
    except AttachmentTooLargeError as exc:
        logger.warning(
            "Attachment '%s' passed the %d byte limit while downloading",
            filename,
            exc.max_bytes,
        )
        return None, None, exc.bytes_read
    except Exception:
        logger.warning(
            "Failed to fetch attachment '%s' from %s",
            filename,
            url,
            exc_info=True,
        )
        return None, None, 0

    if data_bytes is None:
        logger.warning(
            "Fetch returned None for attachment '%s'",
            filename,
        )
        return None, None, 0

    actual_size = len(data_bytes)

    if actual_size > max_bytes:
        logger.warning(
            "Attachment '%s' fetched size %d exceeds limit %d",
            filename,
            actual_size,
            max_bytes,
        )
        return None, None, actual_size

    encoded = base64.b64encode(data_bytes).decode("ascii")

    if mime_type is None:
        mime_type = guess_attachment_type(filename)

    return encoded, mime_type, actual_size
