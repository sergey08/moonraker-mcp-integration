"""Safe Print write tools (phase B), ported from the add-on.

Everything here is opt-in and fail-closed: the policy layer only exposes
these tools when the master switch and the individual permission are both
enabled. Physical print actions require a fresh UUID4 ``operation_id``
and an explicit confirmation phrase; a persistent SQLite journal gives
at-most-once semantics, so replaying an operation_id returns the
original result instead of sending a second physical command. A lost
Moonraker response is reported honestly as ``unconfirmed`` and is never
retried automatically.

G-code upload is staged locally in bounded, strictly sequenced base64
chunks, verified by SHA-256, and only then uploaded with
``print=false``. Uploading never starts a print.

No arbitrary HTTP paths, G-code execution, power switching or file
deletion exist here. Synchronous filesystem work (journal, staging) is
run through an injected ``run_sync`` callable so Home Assistant can use
its executor; offline tests use a thread.
"""

import asyncio
import base64
import binascii
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import stat
import time
import urllib.parse
import uuid
from contextlib import closing
from dataclasses import dataclass, field
from pathlib import Path

try:
    from .client import MoonrakerError, validate_filename
except ImportError:  # Offline tests
    from client import MoonrakerError, validate_filename

# --- Limits (same values as the add-on) ---------------------------------

MAX_UPLOAD_BYTES = 32 * 1024 * 1024
MAX_CHUNK_BYTES = 8192
MAX_ACTIVE_PARTS = 4
MAX_PARTIAL_BYTES = 64 * 1024 * 1024
JOURNAL_CAPACITY = 100000
MIN_STALE_SECONDS = 24 * 60 * 60
MAX_STALE_SECONDS = 30 * 24 * 60 * 60
DEFAULT_STALE_SECONDS = 7 * 24 * 60 * 60

SHA_RE = re.compile(r"^[a-fA-F0-9]{64}$")
STAGE_NAME_RE = re.compile(
    r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,149}\.(?:gcode|gco)$", re.I
)

ACTIONS = {
    "pause": {
        "allowed": frozenset(("printing",)),
        "endpoint": "/printer/print/pause",
    },
    "resume": {
        "allowed": frozenset(("paused",)),
        "endpoint": "/printer/print/resume",
    },
    "cancel": {
        "allowed": frozenset(("printing", "paused")),
        "endpoint": "/printer/print/cancel",
    },
    "start": {
        "allowed": frozenset(("standby", "complete", "cancelled")),
        "endpoint": "/printer/print/start",
    },
}

# Read-back window after a lost RESUME response (GET only, never a
# second POST), matching the add-on behaviour validated in real use.
RESUME_OBSERVATION_SECONDS = 4.0
RESUME_OBSERVATION_ATTEMPTS = 6


class SafePrintError(MoonrakerError):
    """Safe, user-facing Safe Print error."""


@dataclass
class SafePrintContext:
    """Runtime dependencies for the write tools.

    ``journal`` and ``staging_dir`` live under Home Assistant's private
    ``.storage/moonraker_mcp/`` directory in production.
    """

    client: object
    journal: "OperationJournal"
    staging_dir: Path
    write_enabled: bool = False
    run_sync: object = field(default=None)

    async def sync(self, func, *args):
        if self.run_sync is not None:
            return await self.run_sync(func, *args)
        return await asyncio.to_thread(func, *args)


# --- Operation journal (at-most-once, persistent) -----------------------


def validate_operation_id(value):
    if not isinstance(value, str) or len(value) != 36:
        raise SafePrintError("A canonical UUID4 operation_id is required")
    try:
        parsed = uuid.UUID(value)
    except ValueError as exc:
        raise SafePrintError("Invalid operation_id") from exc
    if parsed.version != 4 or str(parsed) != value:
        raise SafePrintError("A canonical UUID4 operation_id is required")
    return value


class OperationJournal:
    """Persistent reservation journal; a committed row is never removed.

    An uncertain result must be reconciled by reading printer state,
    never by repeating the physical command.
    """

    def __init__(self, path, capacity=JOURNAL_CAPACITY):
        self.path = Path(path)
        self.capacity = capacity

    def _connect(self):
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        conn = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        try:
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS operations "
                "(id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, result TEXT)"
            )
            return conn
        except BaseException:
            conn.close()
            raise

    def reserve(self, operation_id, fingerprint):
        """Reserve an operation; return (fresh, saved_result_or_None)."""
        validate_operation_id(operation_id)
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT fingerprint, result FROM operations WHERE id=?",
                (operation_id,),
            ).fetchone()
            if row:
                conn.commit()
                if row[0] != fingerprint:
                    raise SafePrintError(
                        "Operation identifier already used for different arguments"
                    )
                return False, json.loads(row[1]) if row[1] is not None else None
            count = conn.execute("SELECT COUNT(*) FROM operations").fetchone()[0]
            if count >= self.capacity:
                raise SafePrintError(
                    "Operation journal capacity reached; physical commands blocked"
                )
            conn.execute(
                "INSERT INTO operations VALUES (?, ?, NULL)",
                (operation_id, fingerprint),
            )
            conn.commit()
            return True, None

    def finish(self, operation_id, result):
        with closing(self._connect()) as conn:
            conn.execute(
                "UPDATE operations SET result=? WHERE id=? AND result IS NULL",
                (json.dumps(result, ensure_ascii=False), operation_id),
            )

    def lookup(self, operation_id):
        """Read an existing reservation without creating or changing rows."""
        validate_operation_id(operation_id)
        if not self.path.exists():
            return {"status": "not_found"}
        uri = self.path.resolve().as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as conn:
            row = conn.execute(
                "SELECT result FROM operations WHERE id=?", (operation_id,)
            ).fetchone()
        if row is None:
            return {"status": "not_found"}
        if row[0] is None:
            return {"status": "pending_or_unknown"}
        return {"status": "recorded", "original_result": json.loads(row[0])}


def operation_fingerprint(tool_name, arguments):
    return hashlib.sha256(
        json.dumps(
            [tool_name, arguments], sort_keys=True, separators=(",", ":")
        ).encode()
    ).hexdigest()


# --- G-code staging (bounded, sequential, SHA-256 verified) -------------


def _validate_stage(filename, digest):
    if (
        type(filename) is not str
        or not STAGE_NAME_RE.fullmatch(filename)
        or filename in (".", "..")
    ):
        raise SafePrintError("Invalid staging filename")
    if type(digest) is not str or not SHA_RE.fullmatch(digest):
        raise SafePrintError("Invalid staging SHA-256")


def ensure_private_dir(directory):
    """Create the staging directory private (0700) or fail closed."""
    directory = Path(directory)
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise SafePrintError("Staging directory is not a private directory")
        if info.st_mode & 0o077:
            os.chmod(directory, 0o700)
            if directory.lstat().st_mode & 0o077:
                raise SafePrintError("Staging directory is not private")
    except OSError as exc:
        raise SafePrintError("Unable to prepare staging directory") from exc
    return directory


def _open_staging_dir(directory):
    ensure_private_dir(directory)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    dirfd = os.open(directory, flags)
    try:
        fcntl.flock(dirfd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if os.fstat(dirfd).st_mode & 0o077:
            raise SafePrintError("Staging directory is not private")
    except BaseException:
        os.close(dirfd)
        raise
    return dirfd


def stage_chunk(filename, expected_sha256, offset, chunk_b64, final=False,
                directory=None):
    """Stage one bounded chunk; publish atomically after SHA-256 match."""
    _validate_stage(filename, expected_sha256)
    if type(offset) is not int or not 0 <= offset <= MAX_UPLOAD_BYTES:
        raise SafePrintError("Invalid staging offset")
    if type(final) is not bool or type(chunk_b64) is not str or len(chunk_b64) > 11000:
        raise SafePrintError("Invalid chunk")
    try:
        chunk = base64.b64decode(chunk_b64, validate=True)
    except (ValueError, binascii.Error) as exc:
        raise SafePrintError("Invalid base64 chunk") from exc
    if not 0 < len(chunk) <= MAX_CHUNK_BYTES or offset + len(chunk) > MAX_UPLOAD_BYTES:
        raise SafePrintError("Chunk exceeds staging limits")
    if b"\x00" in chunk:
        raise SafePrintError("Binary G-code refused")
    try:
        dirfd = _open_staging_dir(directory)
        try:
            part = "." + filename + "." + expected_sha256.lower() + ".part"
            active, total = 0, 0
            with os.scandir(dirfd) as entries:
                for entry in entries:
                    if not entry.name.endswith(".part"):
                        continue
                    info = entry.stat(follow_symlinks=False)
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_nlink != 1
                        or info.st_mode & 0o077
                    ):
                        raise SafePrintError("Unsafe staging inventory")
                    active += 1
                    total += info.st_size
            if total + len(chunk) > MAX_PARTIAL_BYTES:
                raise SafePrintError("Staging quota exceeded")
            if offset == 0:
                if active >= MAX_ACTIVE_PARTS:
                    raise SafePrintError("Staging quota exceeded")
                fd = os.open(
                    part,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                    0o600,
                    dir_fd=dirfd,
                )
            else:
                fd = os.open(part, os.O_WRONLY | os.O_NOFOLLOW, dir_fd=dirfd)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or info.st_mode & 0o077
                ):
                    raise SafePrintError("Unsafe staging part")
                if info.st_size != offset:
                    raise SafePrintError("Out-of-order chunk")
                os.lseek(fd, offset, os.SEEK_SET)
                written = os.write(fd, chunk)
                if written != len(chunk):
                    os.ftruncate(fd, offset)
                    raise SafePrintError("Short staging write")
                os.fsync(fd)
                if not final:
                    return {"received_bytes": offset + len(chunk), "complete": False}
                readfd = os.open(part, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dirfd)
                with os.fdopen(readfd, "rb") as stream:
                    payload = stream.read(MAX_UPLOAD_BYTES + 1)
                if (
                    len(payload) != offset + len(chunk)
                    or hashlib.sha256(payload).hexdigest() != expected_sha256.lower()
                ):
                    raise SafePrintError("Final SHA-256 mismatch")
                if b"\x00" in payload:
                    raise SafePrintError("Binary G-code refused")
                # Never overwrite a previously published destination.
                os.link(part, filename, src_dir_fd=dirfd, dst_dir_fd=dirfd,
                        follow_symlinks=False)
                os.unlink(part, dir_fd=dirfd)
                return {
                    "received_bytes": len(payload),
                    "complete": True,
                    "filename": filename,
                    "sha256": expected_sha256.lower(),
                }
            finally:
                os.close(fd)
        finally:
            os.close(dirfd)
    except SafePrintError:
        raise
    except OSError as exc:
        raise SafePrintError("Unable to stage G-code safely") from exc


def abort_staged_chunk(filename, expected_sha256, directory=None):
    """Delete only an unfinished matching part; never a published file."""
    _validate_stage(filename, expected_sha256)
    try:
        dirfd = _open_staging_dir(directory)
        try:
            part = "." + filename + "." + expected_sha256.lower() + ".part"
            fd = os.open(
                part, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dirfd
            )
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                info = os.fstat(fd)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_nlink != 1
                    or info.st_mode & 0o077
                ):
                    raise SafePrintError("Unsafe staging part")
                os.unlink(part, dir_fd=dirfd)
                return {
                    "aborted": True,
                    "filename": filename,
                    "sha256": expected_sha256.lower(),
                }
            finally:
                os.close(fd)
        finally:
            os.close(dirfd)
    except SafePrintError:
        raise
    except OSError as exc:
        raise SafePrintError("Unable to abort staging safely") from exc


def read_staged_gcode(filename, expected_sha256, directory=None):
    """Read a completed staged G-code after exact SHA-256 verification."""
    _validate_stage(filename, expected_sha256)
    try:
        dirfd = _open_staging_dir(directory)
        try:
            fd = os.open(
                filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dirfd
            )
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_UPLOAD_BYTES:
                    raise SafePrintError("Staged G-code must be a bounded regular file")
                if info.st_nlink != 1:
                    raise SafePrintError("Hard-linked staged files are not accepted")
                if info.st_mode & 0o022:
                    raise SafePrintError("Staged file must not be group/world writable")
                with os.fdopen(os.dup(fd), "rb") as stream:
                    content = stream.read(MAX_UPLOAD_BYTES + 1)
            finally:
                os.close(fd)
        finally:
            os.close(dirfd)
    except SafePrintError:
        raise
    except OSError as exc:
        raise SafePrintError("Staged G-code unavailable or unsafe") from exc
    if len(content) != info.st_size or len(content) > MAX_UPLOAD_BYTES:
        raise SafePrintError("Staged G-code size changed")
    if hashlib.sha256(content).hexdigest() != expected_sha256.lower():
        raise SafePrintError("Staged G-code SHA-256 mismatch")
    if b"\x00" in content:
        raise SafePrintError("Binary G-code refused")
    return content


def remove_staged_gcode(filename, expected_sha256, directory=None):
    """Remove a completed staged file after a verified upload."""
    content = read_staged_gcode(filename, expected_sha256, directory)
    try:
        dirfd = _open_staging_dir(directory)
        try:
            os.unlink(filename, dir_fd=dirfd)
        finally:
            os.close(dirfd)
    except OSError as exc:
        raise SafePrintError("Unable to remove staged G-code") from exc
    return len(content)


def cleanup_stale_parts(max_age_seconds=DEFAULT_STALE_SECONDS, directory=None):
    """Housekeeping: only stale, private, unlocked hidden .part files."""
    if type(max_age_seconds) is not int or not (
        MIN_STALE_SECONDS <= max_age_seconds <= MAX_STALE_SECONDS
    ):
        raise SafePrintError("Invalid staging retention period")
    removed = 0
    try:
        dirfd = _open_staging_dir(directory)
        try:
            cutoff = time.time() - max_age_seconds
            with os.scandir(dirfd) as entries:
                names = [e.name for e in entries if e.name.endswith(".part")]
            for name in names:
                match = re.fullmatch(r"\.(.+)\.([a-f0-9]{64})\.part", name)
                if match is None:
                    continue
                try:
                    _validate_stage(match.group(1), match.group(2))
                    fd = os.open(
                        name,
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                        dir_fd=dirfd,
                    )
                except (SafePrintError, OSError):
                    continue
                try:
                    try:
                        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        continue
                    info = os.fstat(fd)
                    if (
                        not stat.S_ISREG(info.st_mode)
                        or info.st_nlink != 1
                        or info.st_mode & 0o077
                        or info.st_mtime > cutoff
                    ):
                        continue
                    os.unlink(name, dir_fd=dirfd)
                    removed += 1
                finally:
                    os.close(fd)
            return {"removed_parts": removed}
        finally:
            os.close(dirfd)
    except SafePrintError:
        raise
    except OSError as exc:
        raise SafePrintError("Unable to clean staging safely") from exc


# --- Print control with preflight ---------------------------------------

_STATE_OBJECTS = (
    "webhooks",
    "print_stats",
    "toolhead",
    "filament_motion_sensor e0_filament",
    "filament_motion_sensor e1_filament",
    "filament_motion_sensor e2_filament",
    "filament_motion_sensor e3_filament",
)


async def _read_state(client):
    """Fresh Klipper/print state; fail closed if anything is missing."""
    path = "/printer/objects/query?" + "&".join(
        urllib.parse.quote(name, safe="") for name in _STATE_OBJECTS
    )
    try:
        data = await client.get_result(path)
    except MoonrakerError as exc:
        raise SafePrintError("Printer state unavailable") from exc
    status = data.get("status") if isinstance(data, dict) else None
    if not isinstance(status, dict):
        raise SafePrintError("Printer state unavailable")
    webhooks = status.get("webhooks")
    stats = status.get("print_stats")
    if not isinstance(webhooks, dict) or webhooks.get("state") != "ready":
        raise SafePrintError("Klipper not ready")
    if not isinstance(stats, dict) or not isinstance(stats.get("state"), str):
        raise SafePrintError("Print state unavailable")
    return status


def _filament_preflight(status):
    """Summarise T0-T3 filament sensors when the printer exposes them.

    Only a hard negative blocks a start: every exposed sensor enabled
    and reporting no filament. A single empty slot never blocks, because
    the job may start on another tool. Missing sensors (non-U1
    printers) are reported as unavailable and do not block.
    """
    detected, enabled = [], []
    for index in range(4):
        sensor = status.get(f"filament_motion_sensor e{index}_filament")
        if not isinstance(sensor, dict):
            continue
        if sensor.get("enabled") is True:
            enabled.append(index)
            if sensor.get("filament_detected") is True:
                detected.append(index)
    return {
        "available": bool(enabled),
        "enabled_slots": [f"T{i}" for i in enabled],
        "detected_slots": [f"T{i}" for i in detected],
        "blocking": bool(enabled) and not detected,
    }


async def execute_print_action(client, action, confirmation, filename=None,
                               expected_filename=None,
                               observation_seconds=RESUME_OBSERVATION_SECONDS,
                               observation_attempts=RESUME_OBSERVATION_ATTEMPTS,
                               sleep=asyncio.sleep):
    """Execute exactly one allowed control action after fresh preflight.

    Confirmation is a second explicit argument, not proof of user
    consent; clients must still obtain human approval before calling.
    """
    if type(action) is not str or action not in ACTIONS:
        raise SafePrintError("Unsupported print action")
    if confirmation != "CONFIRM_" + action.upper():
        raise SafePrintError("Explicit action confirmation required")
    if action == "start":
        try:
            filename = validate_filename(filename)
        except MoonrakerError as exc:
            raise SafePrintError("Invalid G-code filename") from exc
        if not filename.lower().endswith((".gcode", ".gco")):
            raise SafePrintError("Only G-code print files are permitted")
        if expected_filename is not None:
            raise SafePrintError("Unexpected expected filename")
    elif filename is not None:
        raise SafePrintError("Unexpected filename")
    if action == "cancel":
        try:
            expected_filename = validate_filename(expected_filename)
        except MoonrakerError as exc:
            raise SafePrintError("Expected current filename is required") from exc
    elif expected_filename is not None:
        raise SafePrintError("Unexpected expected filename")

    status = await _read_state(client)
    stats = status["print_stats"]
    state = stats["state"]
    if state not in ACTIONS[action]["allowed"]:
        raise SafePrintError("Printer state does not allow requested action")
    if action == "cancel" and stats.get("filename") != expected_filename:
        raise SafePrintError("Current print does not match expected filename")

    preflight = None
    if action == "start":
        # Verify the exact G-code exists before starting; an arbitrary
        # filename from an MCP client is never enough.
        try:
            metadata = await client.get_result(
                "/server/files/metadata", {"filename": filename}
            )
        except MoonrakerError as exc:
            raise SafePrintError("Requested G-code could not be verified") from exc
        if (
            not isinstance(metadata, dict)
            or not isinstance(metadata.get("size"), (int, float))
            or isinstance(metadata.get("size"), bool)
            or metadata["size"] <= 0
        ):
            raise SafePrintError("G-code metadata missing or empty")
        filament = _filament_preflight(status)
        if filament["blocking"]:
            raise SafePrintError(
                "No filament detected on any enabled tool; start refused"
            )
        preflight = {
            "filename": filename,
            "size_bytes": int(metadata["size"]),
            "filament": filament,
        }

    endpoint = ACTIONS[action]["endpoint"]
    params = {"filename": filename} if action == "start" else None
    try:
        result = await client.post_result(endpoint, params)
    except MoonrakerError as exc:
        # The POST may have reached Moonraker even if the reply was
        # lost. Never retry a non-idempotent action automatically;
        # read-only reconciliation is permitted for RESUME.
        if action == "resume" and isinstance(stats.get("filename"), str) and stats["filename"]:
            observed = await _observe_resume(
                client, stats["filename"], observation_seconds,
                observation_attempts, sleep,
            )
            if observed is not None:
                return {
                    "accepted": False,
                    "action": action,
                    "previous_state": state,
                    "observed_state": observed["state"],
                    "outcome": "response_lost_state_changed",
                    "observation_attempts": observed["attempts"],
                    "note": (
                        "Response lost; matching job is now printing or "
                        "complete. Do not retry automatically."
                    ),
                }
        raise SafePrintError(
            "Control request outcome unknown; do not retry automatically"
        ) from exc
    if result != "ok":
        raise SafePrintError("Moonraker did not confirm operation")
    output = {
        "accepted": True,
        "action": action,
        "previous_state": state,
        "note": (
            "Moonraker accepted request; verify current printer state "
            "before claiming completion"
        ),
    }
    if preflight is not None:
        output["preflight"] = preflight
    return output


async def _observe_resume(client, filename, seconds, attempts_limit, sleep):
    """Bounded GET-only read-back after a lost RESUME response."""
    deadline = time.monotonic() + seconds
    attempts = 0
    while attempts < attempts_limit:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        attempts += 1
        try:
            status = await _read_state(client)
            stats = status["print_stats"]
            if stats.get("filename") != filename:
                break  # Another job must never confirm this resume.
            if stats.get("state") in ("printing", "complete"):
                return {"state": stats["state"], "attempts": attempts}
        except SafePrintError:
            pass
        remaining = deadline - time.monotonic()
        if remaining <= 0 or attempts >= attempts_limit:
            break
        await sleep(min(0.5, remaining))
    return None


# --- Tool handlers --------------------------------------------------------


def _exact_args(arguments, required):
    if not isinstance(arguments, dict) or set(arguments) != set(required):
        raise SafePrintError("Invalid tool arguments")
    return arguments


def _require_context(context):
    if context is None:
        raise SafePrintError("Safe Print is not configured")
    return context


async def _print_action_handler(context, tool_name, action, arguments):
    context = _require_context(context)
    required = {"confirmation", "operation_id"}
    if action == "start":
        required.add("filename")
    if action == "cancel":
        required.add("expected_filename")
    _exact_args(arguments, required)
    if any(not isinstance(value, str) or len(value) > 512
           for value in arguments.values()):
        raise SafePrintError("Invalid print control arguments")
    validate_operation_id(arguments["operation_id"])
    if arguments["confirmation"] != "CONFIRM_" + action.upper():
        raise SafePrintError("Explicit action confirmation required")
    # Validate filename shape before reserving, like the add-on gateway.
    if action == "start":
        validate_filename(arguments["filename"])
    if action == "cancel":
        validate_filename(arguments["expected_filename"])

    fingerprint = operation_fingerprint(tool_name, arguments)
    try:
        fresh, saved = await context.sync(
            context.journal.reserve, arguments["operation_id"], fingerprint
        )
    except SafePrintError:
        raise
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise SafePrintError(
            "Operation journal rejected request; no physical action sent"
        ) from exc
    if not fresh:
        result = saved if saved is not None else {
            "accepted": False,
            "outcome": "pending_or_unknown",
            "note": (
                "Operation already reserved. Check printer state; do not "
                "retry with a new identifier."
            ),
        }
        return dict(result, replayed=True)
    try:
        result = await execute_print_action(
            context.client,
            action,
            arguments["confirmation"],
            filename=arguments.get("filename"),
            expected_filename=arguments.get("expected_filename"),
        )
    except MoonrakerError as exc:
        # Journal the honest outcome; the reservation is never reused
        # for a second physical command.
        result = {
            "accepted": False,
            "action": action,
            "outcome": "unconfirmed",
            "reason": str(exc),
            "note": "Check printer state; do not retry automatically.",
        }
    try:
        await context.sync(
            context.journal.finish, arguments["operation_id"], result
        )
    except (sqlite3.Error, OSError, ValueError):
        return {
            "accepted": False,
            "action": action,
            "outcome": "pending_or_unknown",
            "note": "Result not persisted; check printer state. Do not retry.",
            "replayed": False,
        }
    return dict(result, replayed=False)


async def tool_safe_print_start(client, arguments, context=None):
    return await _print_action_handler(
        context, "moonraker_safe_print_start", "start", arguments
    )


async def tool_safe_print_pause(client, arguments, context=None):
    return await _print_action_handler(
        context, "moonraker_safe_print_pause", "pause", arguments
    )


async def tool_safe_print_resume(client, arguments, context=None):
    return await _print_action_handler(
        context, "moonraker_safe_print_resume", "resume", arguments
    )


async def tool_safe_print_cancel(client, arguments, context=None):
    return await _print_action_handler(
        context, "moonraker_safe_print_cancel", "cancel", arguments
    )


async def tool_safe_print_operation_status(client, arguments, context=None):
    context = _require_context(context)
    _exact_args(arguments, {"operation_id"})
    validate_operation_id(arguments["operation_id"])
    try:
        result = await context.sync(
            context.journal.lookup, arguments["operation_id"]
        )
    except (sqlite3.Error, OSError, ValueError) as exc:
        raise SafePrintError("Operation journal unavailable") from exc
    if result["status"] != "not_found":
        try:
            status = await _read_state(context.client)
            state = status["print_stats"].get("state")
            result["current_observation"] = {
                "state": state
                if state in ("standby", "printing", "paused", "complete",
                             "cancelled", "error")
                else "unknown",
                "causality_confirmed": False,
            }
        except SafePrintError:
            result["current_observation"] = {
                "state": "unavailable",
                "causality_confirmed": False,
            }
    result["note"] = (
        "Historical result is immutable; current observation does not "
        "prove execution of this operation. Do not retry physical "
        "commands automatically."
    )
    return result


async def tool_safe_gcode_stage_chunk(client, arguments, context=None):
    context = _require_context(context)
    _exact_args(
        arguments,
        {"filename", "sha256", "offset", "chunk_b64", "final", "confirmation"},
    )
    if arguments["confirmation"] != "CONFIRM_STAGE":
        raise SafePrintError("Explicit staging confirmation required")

    def _stage():
        cleanup_stale_parts(DEFAULT_STALE_SECONDS, context.staging_dir)
        return stage_chunk(
            arguments["filename"],
            arguments["sha256"],
            arguments["offset"],
            arguments["chunk_b64"],
            arguments["final"],
            context.staging_dir,
        )

    return await context.sync(_stage)


async def tool_safe_gcode_abort_stage(client, arguments, context=None):
    context = _require_context(context)
    _exact_args(arguments, {"filename", "sha256", "confirmation"})
    if arguments["confirmation"] != "CONFIRM_ABORT_STAGE":
        raise SafePrintError("Explicit staging abort confirmation required")
    return await context.sync(
        abort_staged_chunk,
        arguments["filename"],
        arguments["sha256"],
        context.staging_dir,
    )


async def tool_safe_gcode_upload(client, arguments, context=None):
    context = _require_context(context)
    _exact_args(arguments, {"filename", "sha256", "confirmation"})
    if arguments["confirmation"] != "CONFIRM_UPLOAD":
        raise SafePrintError("Explicit upload confirmation required")
    content = await context.sync(
        read_staged_gcode,
        arguments["filename"],
        arguments["sha256"],
        context.staging_dir,
    )
    result = await context.client.upload_gcode(
        arguments["filename"], content, arguments["sha256"]
    )
    # The staged copy has served its purpose; removing it keeps the
    # staging quota honest. A cleanup failure never un-uploads.
    try:
        await context.sync(
            remove_staged_gcode,
            arguments["filename"],
            arguments["sha256"],
            context.staging_dir,
        )
        result["staged_copy_removed"] = True
    except SafePrintError:
        result["staged_copy_removed"] = False
    return result
