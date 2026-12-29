"""Bounded Moonraker REST client.

The transport is injected so the module stays testable without Home
Assistant: in production it wraps HA's aiohttp session, in tests it is a
fake. Reads use fixed GET paths plus Moonraker's Spoolman proxy with a
hard-coded inner GET. Writes (phase B Safe Print) are restricted to the
four fixed print-control endpoints and the G-code upload endpoint with
``print=false``; there is no arbitrary path, G-code execution or power
switching. Redirects are never followed by the transport, so
credentials cannot leak to a redirect destination.
"""

import asyncio
import hashlib
import json
import math
import secrets
import unicodedata
import urllib.parse

MAX_RESPONSE_BYTES = 1024 * 1024
MAX_PREVIEW_BYTES = 16 * 1024
_CHUNK_BYTES = 64 * 1024


class MoonrakerError(ValueError):
    """Safe, user-facing Moonraker access error (no URLs or secrets)."""


class MoonrakerTimeoutError(MoonrakerError):
    """Moonraker did not answer in time; a POST outcome is unknown."""


async def read_response_body(content, max_bytes=MAX_RESPONSE_BYTES):
    """Read an aiohttp response body fully, bounded and fail-closed.

    ``StreamReader.read(n)`` may return a partial chunk before EOF, so
    accumulate ``iter_chunked`` until the stream ends. Responses over
    ``max_bytes`` are rejected without buffering beyond the cap.
    """
    chunks = []
    total = 0
    async for chunk in content.iter_chunked(_CHUNK_BYTES):
        total += len(chunk)
        if total > max_bytes:
            raise MoonrakerError("Moonraker response too large")
        chunks.append(chunk)
    return b"".join(chunks)


def validate_base_url(base_url):
    """Require a fixed Moonraker origin; no credentials, paths or queries."""
    if (
        not isinstance(base_url, str)
        or not base_url
        or any(ord(char) <= 32 or ord(char) == 127 for char in base_url)
    ):
        raise MoonrakerError("Invalid Moonraker base URL")
    try:
        parsed = urllib.parse.urlsplit(base_url)
        parsed.port
    except ValueError as exc:
        raise MoonrakerError("Invalid Moonraker base URL") from exc
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
        or not parsed.netloc
        or "@" in parsed.netloc
        or "%" in parsed.netloc
        or any(char in parsed.netloc for char in ("\\", "#", "?"))
    ):
        raise MoonrakerError("Invalid Moonraker base URL")
    return base_url.rstrip("/")


def validate_filename(filename):
    """Validate a relative G-code path inside the gcodes root."""
    if not isinstance(filename, str) or not filename or len(filename) > 512:
        raise MoonrakerError("Invalid filename")
    if filename.startswith(("/", "\\")) or "\\" in filename or "\x00" in filename:
        raise MoonrakerError("Invalid filename")
    if "%" in filename:
        raise MoonrakerError("Percent-encoded filenames are not permitted")
    for part in filename.split("/"):
        normalized = unicodedata.normalize("NFKC", part)
        if part in ("", ".", "..") or normalized in ("", ".", ".."):
            raise MoonrakerError("Invalid filename")
        if "/" in normalized or "\\" in normalized:
            raise MoonrakerError("Ambiguous Unicode filename")
        if any(
            ord(char) < 32
            or ord(char) == 127
            or unicodedata.category(char) in ("Cf", "Cs")
            for char in part
        ):
            raise MoonrakerError("Invalid filename")
    return filename


def safe_text(value, maximum=180):
    if not isinstance(value, str):
        return None
    return "".join(char for char in value if char.isprintable())[:maximum]


def safe_number(value, minimum=None, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value):
        return None
    if minimum is not None and value < minimum:
        return None
    if maximum is not None and value > maximum:
        return None
    return round(value, 3)


def safe_version(value, maximum=80):
    if (
        isinstance(value, str)
        and 0 < len(value) <= maximum
        and value.isascii()
        and all(char.isalnum() or char in ".+_:-" for char in value)
    ):
        return value
    return None


def _prepare_upload(filename, content, expected_sha256):
    """Validate G-code and build the multipart body.

    Hashing and copying up to 32 MiB is blocking work: callers on the
    event loop must run this in a worker thread.
    """
    if not isinstance(filename, str) or "/" in filename:
        raise MoonrakerError("Only flat filenames allowed")
    validate_filename(filename)
    if any(ch in filename for ch in ('"', ";")):
        raise MoonrakerError("Unsafe multipart filename")
    if not filename.lower().endswith((".gcode", ".gco")):
        raise MoonrakerError("Only G-code accepted")
    if type(content) is not bytes or not 0 < len(content) <= 32 * 1024 * 1024:
        raise MoonrakerError("Invalid G-code size")
    digest = hashlib.sha256(content).hexdigest()
    if (
        type(expected_sha256) is not str
        or len(expected_sha256) != 64
        or digest != expected_sha256.lower()
    ):
        raise MoonrakerError("SHA-256 mismatch")
    if b"\x00" in content:
        raise MoonrakerError("Binary input refused")
    boundary = "moonraker-safe-" + secrets.token_hex(24)
    body = bytearray()
    for key, value in (("root", "gcodes"), ("path", ""), ("print", "false")):
        body.extend(
            (
                "--" + boundary
                + '\r\nContent-Disposition: form-data; name="'
                + key + '"\r\n\r\n' + value + "\r\n"
            ).encode()
        )
    body.extend(
        (
            "--" + boundary
            + '\r\nContent-Disposition: form-data; name="file"; filename="'
            + filename
            + '"\r\nContent-Type: application/octet-stream\r\n\r\n'
        ).encode()
    )
    body.extend(content)
    body.extend(("\r\n--" + boundary + "--\r\n").encode())
    return bytes(body), boundary, digest



class MoonrakerClient:
    """Read-only Moonraker access over an injected async transport.

    Transport contract: ``await transport(method, url, headers, body)``
    returns ``(status, raw_bytes)`` and raises ``MoonrakerError`` (or
    ``TimeoutError``/``OSError``) for unreachable endpoints. It must not
    follow redirects.
    """

    def __init__(self, transport, base_url, api_key=""):
        self._transport = transport
        self.base_url = validate_base_url(base_url)
        self._api_key = api_key or ""

    def _headers(self, content_type=None):
        headers = {"Accept": "application/json"}
        if content_type:
            headers["Content-Type"] = content_type
        if self._api_key:
            headers["X-Api-Key"] = self._api_key
        return headers

    async def _request(
        self, method, path, body=None, max_bytes=MAX_RESPONSE_BYTES,
        not_found_message=None, content_type=None, accepted_statuses=(200,),
    ):
        url = self.base_url + path
        if content_type is None and body is not None:
            content_type = "application/json"
        headers = self._headers(content_type)
        try:
            status, raw = await self._transport(method, url, headers, body)
        except MoonrakerError:
            raise
        except TimeoutError as exc:
            raise MoonrakerTimeoutError("Moonraker did not answer in time") from exc
        except OSError as exc:
            raise MoonrakerError("Moonraker is unreachable") from exc
        if status in (401, 403):
            raise MoonrakerError("Moonraker rejected the authentication")
        if status == 404 and not_found_message:
            raise MoonrakerError(not_found_message)
        if status not in accepted_statuses:
            raise MoonrakerError("Moonraker returned an HTTP error")
        if len(raw) > max_bytes:
            raise MoonrakerError("Moonraker response too large")
        return raw

    async def get_result(
        self, path, params=None, max_bytes=MAX_RESPONSE_BYTES,
        not_found_message=None,
    ):
        """GET a fixed Moonraker path and return its ``result`` payload."""
        if params:
            path = path + "?" + urllib.parse.urlencode(params)
        raw = await self._request(
            "GET", path, max_bytes=max_bytes,
            not_found_message=not_found_message,
        )
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise MoonrakerError("Invalid Moonraker JSON response") from exc
        if not isinstance(data, dict) or "result" not in data:
            raise MoonrakerError("Unexpected Moonraker response")
        return data["result"]

    async def get_raw(self, path, max_bytes=MAX_PREVIEW_BYTES):
        return await self._request("GET", path, max_bytes=max_bytes)

    async def spoolman_get(self, spoolman_path):
        """Inner-GET through Moonraker's Spoolman proxy; fixed paths only."""
        if spoolman_path not in ("/v1/spool",) and not (
            spoolman_path.startswith("/v1/spool/")
            and spoolman_path.rsplit("/", 1)[-1].isdigit()
        ):
            raise MoonrakerError("Spoolman path is not permitted")
        payload = json.dumps(
            {
                "request_method": "GET",
                "path": spoolman_path,
                "use_v2_response": True,
            },
            separators=(",", ":"),
        ).encode("utf-8")
        raw = await self._request(
            "POST", "/server/spoolman/proxy", body=payload, max_bytes=256 * 1024
        )
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise MoonrakerError("Invalid Spoolman response") from exc
        body = data.get("result") if isinstance(data, dict) else None
        if not isinstance(body, dict) or body.get("error") is not None:
            raise MoonrakerError("Spoolman unavailable or returned an error")
        return body.get("response")


    # --- Safe Print writes (fixed endpoints only) ---------------------

    _PRINT_ENDPOINTS = frozenset(
        (
            "/printer/print/start",
            "/printer/print/pause",
            "/printer/print/resume",
            "/printer/print/cancel",
        )
    )

    async def post_result(self, path, params=None):
        """POST one fixed print-control endpoint; return its result.

        Only the four Safe Print endpoints are permitted, and only the
        start endpoint may carry a filename parameter. A timeout raises
        :class:`MoonrakerTimeoutError`: the command may still have
        reached Moonraker, so callers must not retry automatically.
        """
        if path not in self._PRINT_ENDPOINTS:
            raise MoonrakerError("Print control path is not permitted")
        if params:
            if path != "/printer/print/start" or set(params) != {"filename"}:
                raise MoonrakerError("Print control parameters are not permitted")
            validate_filename(params["filename"])
            path = path + "?" + urllib.parse.urlencode(params)
        raw = await self._request("POST", path, body=b"", max_bytes=16 * 1024)
        try:
            data = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise MoonrakerError("Invalid Moonraker JSON response") from exc
        if not isinstance(data, dict) or "result" not in data:
            raise MoonrakerError("Unexpected Moonraker response")
        return data["result"]

    async def upload_gcode(self, filename, content, expected_sha256):
        """Upload staged G-code with print=false; never starts a print."""
        body, boundary, digest = await asyncio.to_thread(
            _prepare_upload, filename, content, expected_sha256
        )
        raw = await self._request(
            "POST",
            "/server/files/upload",
            body=body,
            max_bytes=16 * 1024,
            content_type="multipart/form-data; boundary=" + boundary,
            # Moonraker answers uploads with 201 Created; older builds
            # used 200. Both carry the same verified result payload.
            accepted_statuses=(200, 201),
        )
        try:
            result = json.loads(raw)
        except (ValueError, UnicodeError) as exc:
            raise MoonrakerError("Invalid upload response") from exc
        # Moonraker forks answer either {"result": {...}} or the bare
        # payload {"item": {...}, "print_started": false, ...}.
        received = result.get("result") if isinstance(result, dict) else None
        if not isinstance(received, dict):
            received = result if isinstance(result, dict) else None
        if not isinstance(received, dict):
            # Never infer success from the HTTP status alone.
            raise MoonrakerError("Upload response could not be verified")
        if received.get("print_started") or received.get("print_queued"):
            raise MoonrakerError("Upload unexpectedly started or queued a print")
        item = received.get("item")
        root = received.get("root")
        if root is None and isinstance(item, dict):
            root = item.get("root")
        if root != "gcodes":
            raise MoonrakerError("Upload response root mismatch")
        if not isinstance(item, dict) or item.get("path") != filename:
            raise MoonrakerError("Upload response path mismatch")
        return {
            "uploaded": True,
            "filename": filename,
            "sha256_local": digest,
            "size_bytes": len(content),
            "print_requested": False,
            "note": (
                "Upload requested print=false; printer state and remote "
                "file integrity are unverified."
            ),
        }
