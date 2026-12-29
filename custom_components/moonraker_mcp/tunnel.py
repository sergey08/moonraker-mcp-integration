"""Optional OpenAI Secure MCP Tunnel client (ChatGPT connector).

Calqued from the Obsidian MCP integration: the official ``tunnel-client``
binary is never bundled or downloaded; the user places it manually in the
private storage directory. The runtime key lives in a 0600 file and is
passed to the client as ``file:`` so it never appears in process
arguments or logs. Everything is fail-closed: without tunnel id, binary
or key the tunnel simply does not start.

The tunnel points at an ephemeral loopback bridge that rejects browser
``Origin`` headers and non-local hosts, and injects the integration's own
Bearer token before handing the message to the MCP handler, exactly like
the add-on bridge did.
"""

import asyncio
import json
import logging
import os
import re
import stat
import tempfile
import time
from hmac import compare_digest
from pathlib import Path

_LOGGER = logging.getLogger(__name__)

TUNNEL_ID_RE = re.compile(r"^tunnel_[A-Za-z0-9_-]+$")
MAX_BODY = 1024 * 1024
MAX_HEADER_BYTES = 64 * 1024
RESTART_DELAYS = (5, 15, 30, 60, 120, 300)
STOP_TIMEOUT = 5
MAX_LOG_LINE = 500
MAX_LOG_LINES_PER_RUN = 200
LOG_SUMMARY_INTERVAL = 300  # seconds between repeat summaries
LOG_SUMMARY_EVERY = 50  # ...or every this many repeats, whichever first
_SECRET_RE = re.compile(r"(sk-[A-Za-z0-9_-]{8,}|tunnel_[A-Za-z0-9_-]+|Bearer\s+\S+)", re.I)


def sanitize_log_line(line, secrets=()):
    """Bound and redact one tunnel-client output line."""
    if isinstance(line, bytes):
        line = line.decode("utf-8", "replace")
    text = str(line).strip()
    for secret in secrets:
        if secret:
            text = text.replace(str(secret), "[redacted]")
    text = _SECRET_RE.sub("[redacted]", text)
    return text[:MAX_LOG_LINE]


_LOG_NOISE_RE = re.compile(
    r"^(?:\d{4}/\d{2}/\d{2} )?\d{2}:\d{2}:\d{2}(?:\.\d+)? ?"
    r"|\b(?:client_instance_id|request_id|req|retry_in_ms)=\S+"
    r"|\breq_[0-9a-f]+\b|\b[0-9a-f]{16,}\b",
    re.I,
)


def log_fingerprint(line):
    """Identity of a log line ignoring timestamps and per-request ids."""
    return _LOG_NOISE_RE.sub("", line).strip().lower()


class LogDeduper:
    """First occurrence logs; repeats collapse into periodic summaries.

    A rejected runtime key makes tunnel-client warn every ~10 s with
    only the timestamp/request id changing: logging each one floods
    the Home Assistant log (200 identical warnings in beta.2).
    """

    def __init__(self, clock=time.monotonic,
                 interval=LOG_SUMMARY_INTERVAL, every=LOG_SUMMARY_EVERY):
        self._clock = clock
        self._interval = interval
        self._every = every
        self._fingerprint = None
        self._repeats = 0
        self._since = None

    def feed(self, line):
        """Return lines to log for this occurrence (possibly none)."""
        fingerprint = log_fingerprint(line)
        now = self._clock()
        if fingerprint != self._fingerprint:
            out = self._summary()
            self._fingerprint = fingerprint
            self._repeats = 0
            self._since = now
            return out + [line]
        self._repeats += 1
        if self._repeats >= self._every or now - self._since >= self._interval:
            return self._summary(reset_clock=True)
        return []

    def _summary(self, reset_clock=False):
        if not self._repeats:
            return []
        repeats, self._repeats = self._repeats, 0
        if reset_clock:
            self._since = self._clock()
        return [f"previous tunnel-client message repeated {repeats} "
                f"more time(s); still occurring"]

    def flush(self):
        return self._summary()


class TunnelError(Exception):
    """Tunnel preflight or lifecycle failure (never carries secrets)."""


def validate_tunnel_id(value):
    """Return the tunnel id or raise TunnelError."""
    value = (value or "").strip()
    if not TUNNEL_ID_RE.match(value):
        raise TunnelError("Tunnel ID must start with tunnel_")
    return value


def validate_runtime_key(value):
    """Basic shape check; the key itself is never logged or returned."""
    value = (value or "").strip()
    if len(value) < 16 or any(ch.isspace() for ch in value):
        raise TunnelError("Invalid tunnel runtime key")
    return value


def ensure_private_dir(directory):
    directory = Path(directory)
    try:
        directory.mkdir(parents=True, exist_ok=True, mode=0o700)
        info = directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise TunnelError("Tunnel directory is not a private directory")
        if info.st_mode & 0o077:
            os.chmod(directory, 0o700)
            if directory.lstat().st_mode & 0o077:
                raise TunnelError("Tunnel directory is not private")
    except OSError as exc:
        raise TunnelError("Unable to prepare tunnel directory") from exc
    return directory


class TunnelPaths:
    """Private on-disk layout under .storage/moonraker_mcp/tunnel/."""

    def __init__(self, root):
        self.root = Path(root)
        self.bin_dir = self.root / "bin"
        self.binary = self.bin_dir / "tunnel-client"
        self.api_key_file = self.root / "api-key"
        self.run_dir = self.root / "run"
        self.health_url_file = self.run_dir / "health.url"

    def prepare(self):
        for directory in (self.root, self.bin_dir, self.run_dir):
            ensure_private_dir(directory)
        return self

    def has_key(self):
        try:
            return self.api_key_file.is_file() and self.api_key_file.stat().st_size > 0
        except OSError:
            return False

    def presence(self):
        """Return (key stored, binary present); touches disk.

        Callers on the event loop must run this in an executor job.
        """
        return self.has_key(), self.binary.is_file()

    def store_key(self, key):
        """Atomically write the runtime key as a 0600 private file."""
        key = validate_runtime_key(key)
        self.prepare()
        fd, tmp = tempfile.mkstemp(dir=self.root, prefix=".api-key-")
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(key)
            os.replace(tmp, self.api_key_file)
            os.chmod(self.api_key_file, 0o600)
        except BaseException:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise

    def preflight(self, tunnel_id):
        """Fail closed unless id, executable binary and key are present."""
        validate_tunnel_id(tunnel_id)
        self.prepare()
        try:
            info = self.binary.lstat()
        except OSError as exc:
            raise TunnelError(
                "tunnel-client binary not found in the private tunnel "
                "directory; place the official binary there first"
            ) from exc
        if (
            not stat.S_ISREG(info.st_mode)
            or stat.S_ISLNK(info.st_mode)
            or not info.st_mode & stat.S_IXUSR
        ):
            raise TunnelError("tunnel-client is not an executable file")
        if not self.has_key():
            raise TunnelError("Tunnel runtime key is not stored")
        if self.api_key_file.stat().st_mode & 0o077:
            os.chmod(self.api_key_file, 0o600)
        return True


def build_command(paths, tunnel_id, bridge_port):
    """tunnel-client argv; the key is referenced as file:, never inline."""
    return [
        str(paths.binary),
        "run",
        "--control-plane.tunnel-id",
        tunnel_id,
        "--control-plane.api-key",
        f"file:{paths.api_key_file}",
        "--mcp.server-url",
        f"channel=main,url=http://127.0.0.1:{bridge_port}/mcp",
        "--health.listen-addr",
        "127.0.0.1:0",
        "--health.url-file",
        str(paths.health_url_file),
    ]


def sanitized_env():
    """Minimal environment: no Supervisor or Home Assistant credentials."""
    env = {}
    for name in ("PATH", "HOME", "LANG", "LC_ALL", "TZ", "SSL_CERT_FILE",
                 "SSL_CERT_DIR"):
        if name in os.environ:
            env[name] = os.environ[name]
    env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")
    return env


class LoopbackBridge:
    """Ephemeral 127.0.0.1 HTTP bridge injecting the Bearer token.

    ``handler(token, message)`` returns the JSON-RPC response dict or
    None for notifications. Only POST /mcp from loopback with a local
    Host header and no Origin is accepted.
    """

    def __init__(self, token, handler):
        self._token = token
        self._handler = handler
        self._server = None
        self.port = None

    async def start(self):
        self._server = await asyncio.start_server(
            self._handle, "127.0.0.1", 0
        )
        self.port = self._server.sockets[0].getsockname()[1]
        return self.port

    async def stop(self):
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    async def _handle(self, reader, writer):
        try:
            status, payload = await self._process(reader)
        except Exception:  # never leak internals to the tunnel
            status, payload = 500, {"error": "internal"}
        body = b"" if payload is None else json.dumps(payload).encode()
        writer.write(
            f"HTTP/1.1 {status} X\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\n"
            "Connection: close\r\n\r\n".encode() + body
        )
        try:
            await writer.drain()
        finally:
            writer.close()

    async def _process(self, reader):
        head = await asyncio.wait_for(
            reader.readuntil(b"\r\n\r\n"), timeout=15
        )
        if len(head) > MAX_HEADER_BYTES:
            return 431, {"error": "headers too large"}
        lines = head.decode("iso-8859-1").split("\r\n")
        method, _, target = lines[0].partition(" ")
        target = target.split(" ")[0]
        headers = {}
        for line in lines[1:]:
            name, sep, value = line.partition(":")
            if sep:
                headers[name.strip().lower()] = value.strip()
        if method != "POST" or target != "/mcp":
            return 405, {"error": "method not allowed"}
        if "origin" in headers:
            return 403, {"error": "forbidden"}
        host = headers.get("host", "")
        if host not in (f"127.0.0.1:{self.port}", "127.0.0.1",
                        f"localhost:{self.port}", "localhost"):
            return 403, {"error": "forbidden"}
        try:
            length = int(headers.get("content-length", "0"))
        except ValueError:
            return 400, {"error": "bad request"}
        if length < 0 or length > MAX_BODY:
            return 413, {"error": "too large"}
        raw = await asyncio.wait_for(reader.readexactly(length), timeout=30)
        try:
            message = json.loads(raw)
        except (ValueError, UnicodeError):
            return 400, {
                "jsonrpc": "2.0", "id": None,
                "error": {"code": -32700, "message": "Parse error"},
            }
        # Inject our own Bearer token; the handler re-checks it with
        # compare_digest exactly like the HA HTTP endpoint does.
        response = await self._handler(self._token, message)
        if response is None:
            return 202, None
        return 200, response


class TunnelManager:
    """Supervises tunnel-client with bounded restart backoff."""

    def __init__(self, paths, tunnel_id, token, handler,
                 restart_delays=RESTART_DELAYS, spawn=None):
        self.paths = paths
        self.tunnel_id = tunnel_id
        self._token = token
        self._handler = handler
        self._delays = tuple(restart_delays)
        self._spawn = spawn or self._default_spawn
        self._bridge = None
        self._process = None
        self._task = None
        self._stopping = False
        self.state = "stopped"
        self.restarts = 0
        self.last_exit_code = None
        self.last_error = None
        self._log_tasks = set()

    async def _default_spawn(self, command):
        return await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=sanitized_env(),
        )

    def status(self):
        return {
            "state": self.state,
            "restarts": self.restarts,
            "last_exit_code": self.last_exit_code,
            "last_error": self.last_error,
            "key_stored": self.paths.has_key(),
            "binary_present": self.paths.binary.is_file(),
        }

    def _secrets(self):
        secrets = [self.tunnel_id, self._token]
        try:
            secrets.append(self.paths.api_key_file.read_text(encoding="utf-8").strip())
        except OSError:
            pass
        return secrets

    async def _capture_output(self, process):
        stream = getattr(process, "stdout", None)
        if stream is None:
            return
        secrets = await asyncio.to_thread(self._secrets)
        deduper = LogDeduper()
        count = 0

        def emit(line):
            nonlocal count
            count += 1
            if count <= MAX_LOG_LINES_PER_RUN:
                _LOGGER.warning("Moonraker MCP tunnel-client: %s", line)
            elif count == MAX_LOG_LINES_PER_RUN + 1:
                _LOGGER.warning("Moonraker MCP tunnel-client: further output suppressed for this run")

        try:
            async for raw in stream:
                line = sanitize_log_line(raw, secrets)
                if not line:
                    continue
                if any(word in line.lower() for word in
                       ("error", "warn", "fail", "timeout", "timed out", "denied", "unauthorized", "404", "401", "403")):
                    self.last_error = line
                for out in deduper.feed(line):
                    emit(out)
            for out in deduper.flush():
                emit(out)
        except (asyncio.CancelledError, OSError, ValueError):
            pass

    async def start(self):
        """Preflight fail-closed, then supervise in the background."""
        await asyncio.to_thread(self.paths.preflight, self.tunnel_id)
        self._bridge = LoopbackBridge(self._token, self._handler)
        await self._bridge.start()
        self._stopping = False
        self.state = "starting"
        self._task = asyncio.ensure_future(self._supervise())
        return self

    async def _supervise(self):
        attempt = 0
        while not self._stopping:
            command = build_command(self.paths, self.tunnel_id,
                                    self._bridge.port)
            try:
                self._process = await self._spawn(command)
            except OSError:
                _LOGGER.warning("Moonraker MCP tunnel-client failed to start")
                self.state = "failed"
                return
            self.state = "running"
            capture = asyncio.ensure_future(self._capture_output(self._process))
            self._log_tasks.add(capture)
            capture.add_done_callback(self._log_tasks.discard)
            code = await self._process.wait()
            try:
                await asyncio.wait_for(capture, timeout=2)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                capture.cancel()
            self.last_exit_code = code
            self._process = None
            if self._stopping:
                break
            _LOGGER.warning(
                "Moonraker MCP tunnel-client exited with code %s", code
            )
            if attempt >= len(self._delays):
                self.state = "failed"
                _LOGGER.warning(
                    "Moonraker MCP tunnel-client restart budget exhausted"
                )
                return
            delay = self._delays[attempt]
            attempt += 1
            self.restarts += 1
            self.state = "restarting"
            try:
                await asyncio.sleep(delay)
            except asyncio.CancelledError:
                break
        self.state = "stopped"

    async def stop(self):
        self._stopping = True
        if self._process is not None and self._process.returncode is None:
            self._process.terminate()
            try:
                await asyncio.wait_for(self._process.wait(), STOP_TIMEOUT)
            except asyncio.TimeoutError:
                self._process.kill()
                await self._process.wait()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._bridge is not None:
            await self._bridge.stop()
            self._bridge = None
        self.state = "stopped"
