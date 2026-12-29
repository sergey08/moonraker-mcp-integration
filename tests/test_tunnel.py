"""Offline tests for the optional OpenAI tunnel (fake binary)."""

import asyncio
import json
import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path

sys.path.insert(
    0,
    str(Path(__file__).resolve().parents[1]
        / "custom_components" / "moonraker_mcp"),
)

from tunnel import (  # noqa: E402
    LogDeduper,
    LoopbackBridge,
    TunnelError,
    TunnelManager,
    TunnelPaths,
    build_command,
    sanitize_log_line,
    sanitized_env,
    validate_runtime_key,
    validate_tunnel_id,
)

KEY = "sk-test-runtime-key-0123456789"
TOKEN = "t" * 40


def make_paths(tmp, binary=True, key=True):
    paths = TunnelPaths(Path(tmp) / "tunnel").prepare()
    if binary:
        paths.binary.write_text("#!/bin/sh\nexit 0\n")
        os.chmod(paths.binary, 0o700)
    if key:
        paths.store_key(KEY)
    return paths


class PreflightTests(unittest.TestCase):
    def test_id_and_key_validation(self):
        self.assertEqual(validate_tunnel_id(" tunnel_abc-1 "), "tunnel_abc-1")
        for bad in ("", "abc", "tunnel_", "tunnel_a b"):
            with self.assertRaises(TunnelError):
                validate_tunnel_id(bad)
        with self.assertRaises(TunnelError):
            validate_runtime_key("short")
        with self.assertRaises(TunnelError):
            validate_runtime_key("has space in the middle ok")

    def test_preflight_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(TunnelError):
                make_paths(tmp+"/a", binary=False).preflight("tunnel_x")
            with self.assertRaises(TunnelError):
                make_paths(tmp+"/b", key=False).preflight("tunnel_x")
            paths = make_paths(tmp+"/c")
            os.chmod(paths.binary, 0o600)
            with self.assertRaises(TunnelError):
                paths.preflight("tunnel_x")
            os.chmod(paths.binary, 0o700)
            self.assertTrue(paths.preflight("tunnel_x"))

    def test_private_permissions_and_atomic_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            for directory in (paths.root, paths.bin_dir, paths.run_dir):
                self.assertEqual(stat.S_IMODE(directory.stat().st_mode), 0o700)
            self.assertEqual(
                stat.S_IMODE(paths.api_key_file.stat().st_mode), 0o600
            )
            self.assertEqual(paths.api_key_file.read_text(), KEY)
            paths.store_key("sk-rotated-key-0123456789")
            self.assertNotIn(KEY, paths.api_key_file.read_text())

    def test_command_never_contains_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            paths = make_paths(tmp)
            command = build_command(paths, "tunnel_x", 12345)
            joined = " ".join(command)
            self.assertNotIn(KEY, joined)
            self.assertIn(f"file:{paths.api_key_file}", command)
            self.assertIn("channel=main,url=http://127.0.0.1:12345/mcp", command)

    def test_sanitized_env_drops_secrets(self):
        os.environ["SUPERVISOR_TOKEN"] = "nope"
        try:
            self.assertNotIn("SUPERVISOR_TOKEN", sanitized_env())
        finally:
            del os.environ["SUPERVISOR_TOKEN"]


async def http_post(port, body, headers=None, path="/mcp"):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    raw = json.dumps(body).encode()
    lines = [f"POST {path} HTTP/1.1", f"Host: 127.0.0.1:{port}",
             f"Content-Length: {len(raw)}"]
    for name, value in (headers or {}).items():
        lines.append(f"{name}: {value}")
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode() + raw)
    await writer.drain()
    response = await asyncio.wait_for(reader.read(), timeout=5)
    writer.close()
    status = int(response.split(b" ", 2)[1])
    payload = response.split(b"\r\n\r\n", 1)[1]
    return status, json.loads(payload) if payload else None


class BridgeTests(unittest.TestCase):
    def test_bridge_injects_token_and_rejects_origin(self):
        async def scenario():
            seen = []

            async def handler(token, message):
                seen.append(token)
                return {"jsonrpc": "2.0", "id": message["id"],
                        "result": {"ok": True}}

            bridge = LoopbackBridge(TOKEN, handler)
            port = await bridge.start()
            try:
                status, payload = await http_post(
                    port, {"jsonrpc": "2.0", "id": 1, "method": "ping"})
                self.assertEqual(status, 200)
                self.assertTrue(payload["result"]["ok"])
                self.assertEqual(seen, [TOKEN])
                status, _ = await http_post(
                    port, {"id": 2}, {"Origin": "https://evil.example"})
                self.assertEqual(status, 403)
                status, _ = await http_post(port, {"id": 3}, path="/other")
                self.assertEqual(status, 405)
            finally:
                await bridge.stop()

        asyncio.run(scenario())


class FakeProcess:
    def __init__(self, code=1, hang=False):
        self.returncode = None
        self._code = code
        self._hang = hang
        self.terminated = False

    async def wait(self):
        if self._hang and not self.terminated:
            await asyncio.sleep(3600)
        self.returncode = self._code
        return self._code

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.terminated = True


class LifecycleTests(unittest.TestCase):
    def test_restart_backoff_bounded(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                paths = make_paths(tmp)
                spawns = []

                async def spawn(command):
                    spawns.append(command)
                    return FakeProcess(code=1)

                async def handler(token, message):
                    return None

                manager = TunnelManager(
                    paths, "tunnel_x", TOKEN, handler,
                    restart_delays=(0.01, 0.01), spawn=spawn)
                await manager.start()
                await asyncio.wait_for(manager._task, timeout=5)
                self.assertEqual(len(spawns), 3)  # initial + 2 restarts
                self.assertEqual(manager.state, "failed")
                self.assertEqual(manager.restarts, 2)
                self.assertNotIn(KEY, " ".join(spawns[0]))
                await manager.stop()

        asyncio.run(scenario())

    def test_stop_terminates_process(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                paths = make_paths(tmp)
                process = FakeProcess(code=0, hang=True)

                async def spawn(command):
                    return process

                async def handler(token, message):
                    return None

                manager = TunnelManager(
                    paths, "tunnel_x", TOKEN, handler,
                    restart_delays=(0.01,), spawn=spawn)
                await manager.start()
                await asyncio.sleep(0.05)
                self.assertEqual(manager.state, "running")
                await manager.stop()
                self.assertTrue(process.terminated)
                self.assertEqual(manager.state, "stopped")

        asyncio.run(scenario())



class DiagnosticsTests(unittest.TestCase):
    def test_sanitize_redacts_and_bounds(self):
        line = sanitize_log_line(
            f"WARN poll failed tunnel_x {KEY} Bearer abcdef " + "x"*900,
            secrets=[KEY, "tunnel_x"])
        self.assertNotIn(KEY, line); self.assertNotIn("tunnel_x", line)
        self.assertNotIn("abcdef", line); self.assertLessEqual(len(line), 500)

    def test_capture_sets_last_error_and_status(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                paths = make_paths(tmp)
                class Proc(FakeProcess):
                    def __init__(self):
                        super().__init__(code=7)
                        self.stdout = self._lines()
                    async def _lines(self):
                        yield f"ERROR poll transport failed for tunnel_x key {KEY}\n".encode()
                async def spawn(command): return Proc()
                async def handler(token, message): return None
                manager = TunnelManager(paths, "tunnel_x", TOKEN, handler,
                                        restart_delays=(), spawn=spawn)
                await manager.start(); await asyncio.wait_for(manager._task, timeout=5)
                status = manager.status()
                self.assertEqual(status["last_exit_code"], 7)
                self.assertIn("poll transport failed", status["last_error"])
                self.assertNotIn(KEY, status["last_error"])
                self.assertNotIn("tunnel_x", status["last_error"])
                await manager.stop()
        asyncio.run(scenario())

    def test_capture_reads_secrets_off_event_loop(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                paths = make_paths(tmp)
                class Proc(FakeProcess):
                    def __init__(self):
                        super().__init__(code=0)
                        self.stdout = self._lines()
                    async def _lines(self):
                        yield b"INFO connected\n"
                async def spawn(command): return Proc()
                async def handler(token, message): return None
                manager = TunnelManager(paths, "tunnel_x", TOKEN, handler,
                                        restart_delays=(), spawn=spawn)
                seen = {}
                original = manager._secrets
                def recording_secrets():
                    seen["thread"] = threading.get_ident()
                    return original()
                manager._secrets = recording_secrets
                await manager.start()
                await asyncio.wait_for(manager._task, timeout=5)
                self.assertIn("thread", seen)
                self.assertNotEqual(seen["thread"], threading.get_ident())
                await manager.stop()
        asyncio.run(scenario())

    def test_start_preflight_runs_off_event_loop(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                paths = make_paths(tmp)
                self.assertEqual(paths.presence(), (True, True))
                seen = {}
                original = paths.preflight

                def recording_preflight(tunnel_id):
                    seen["thread"] = threading.get_ident()
                    return original(tunnel_id)

                paths.preflight = recording_preflight

                async def spawn(command):
                    return FakeProcess(code=0)

                async def handler(token, message):
                    return None

                manager = TunnelManager(
                    paths, "tunnel_x", TOKEN, handler,
                    restart_delays=(), spawn=spawn)
                await manager.start()
                await asyncio.wait_for(manager._task, timeout=5)
                self.assertIn("thread", seen)
                self.assertNotEqual(seen["thread"], threading.get_ident())
                await manager.stop()

        asyncio.run(scenario())

    def test_deduper_collapses_repeats_with_summary(self):
        now = [0.0]
        deduper = LogDeduper(clock=lambda: now[0], interval=300, every=50)
        line = ("2026/12/18 18:30:23 WARN poll failed; backing off "
                "client_instance_id=ed341e1b99955f92 retry_in_ms=10000 "
                "error=\"401 Unauthorized\"")
        self.assertEqual(deduper.feed(line), [line])
        for i in range(49):
            repeat = line.replace("18:30:23", f"18:31:{i:02d}").replace(
                "ed341e1b99955f92", f"{i:016x}")
            self.assertEqual(deduper.feed(repeat), [])
        summary = deduper.feed(line)  # 50th repeat
        self.assertEqual(len(summary), 1)
        self.assertIn("repeated 50 more time(s)", summary[0])
        # A different message flushes pending repeats first.
        deduper.feed(line); deduper.feed(line)
        out = deduper.feed("INFO connected")
        self.assertIn("repeated 2 more time(s)", out[0])
        self.assertEqual(out[1], "INFO connected")
        # Time-based summary even below the count threshold.
        deduper.feed(line); now[0] += 301
        out = deduper.feed(line)
        self.assertIn("repeated 1 more time(s)", out[0])

    def test_capture_deduplicates_flood(self):
        async def scenario():
            with tempfile.TemporaryDirectory() as tmp:
                paths = make_paths(tmp)
                class Proc(FakeProcess):
                    def __init__(self):
                        super().__init__(code=0)
                        self.stdout = self._lines()
                    async def _lines(self):
                        for i in range(120):
                            yield (f"2026/12/18 18:30:{i % 60:02d} WARN poll "
                                   f"failed 401 Unauthorized req_{i:032x}\n").encode()
                async def spawn(command): return Proc()
                async def handler(token, message): return None
                manager = TunnelManager(paths, "tunnel_x", TOKEN, handler,
                                        restart_delays=(), spawn=spawn)
                with self.assertLogs(level="WARNING") as logs:
                    await manager.start()
                    await asyncio.wait_for(manager._task, timeout=5)
                tunnel_logs = [l for l in logs.output if "tunnel-client" in l]
                self.assertLess(len(tunnel_logs), 10)
                self.assertTrue(any("repeated" in l for l in tunnel_logs))
                self.assertIn("401", manager.status()["last_error"])
                await manager.stop()
        asyncio.run(scenario())

if __name__ == "__main__":
    unittest.main()


class UnifiedPermissionsTests(unittest.TestCase):
    def test_migration_and_master_requirement(self):
        from policy import (
            PERMISSION_KEYS,
            allowed_tools,
            resolve_profiles,
            resolve_write_permissions,
            selection_from_data,
            split_permission_selection,
        )

        legacy = {"profiles": ["files"],
                  "safe_print_permissions": ["enable_write_actions",
                                             "allow_print_pause"]}
        self.assertEqual(selection_from_data(legacy),
                         ["files", "enable_write_actions", "allow_print_pause"])
        legacy_bool = {"profiles": [], "enable_write_actions": True,
                       "allow_print_start": True}
        self.assertEqual(selection_from_data(legacy_bool),
                         ["enable_write_actions", "allow_print_start"])
        # Without master, print actions grant nothing (fail-closed).
        profiles, write = split_permission_selection(
            ["files", "allow_print_start"])
        tools = allowed_tools(profiles, write)
        self.assertIn("moonraker_files_list", tools)
        self.assertNotIn("moonraker_safe_print_start", tools)
        data = {"permissions": ["history", "enable_write_actions",
                                "allow_print_cancel"]}
        self.assertEqual(resolve_profiles(data), ["history"])
        self.assertTrue(resolve_write_permissions(data)["allow_print_cancel"])
        with self.assertRaises(ValueError):
            split_permission_selection(["nope"])
        self.assertEqual(len(PERMISSION_KEYS), 14)

    def test_selector_translations_complete(self):
        import json as _json
        from policy import PERMISSION_KEYS

        root = Path(__file__).resolve().parents[1] / "custom_components" / "moonraker_mcp"
        for name in ("strings.json", "translations/en.json",
                     "translations/es.json"):
            data = _json.loads((root / name).read_text())
            options = data["selector"]["permissions"]["options"]
            self.assertEqual(set(options), set(PERMISSION_KEYS), name)
            self.assertNotIn("Safe Print", _json.dumps(data), name)
