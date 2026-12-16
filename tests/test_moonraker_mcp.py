"""Offline tests for the Moonraker MCP integration core.

Run with: python -m unittest discover -s tests -v
No Home Assistant, printer or network is required; the Moonraker
transport is faked with recorded-shape fixtures (no real data).
"""

import asyncio
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(
    0,
    str(
        Path(__file__).resolve().parents[1]
        / "custom_components"
        / "moonraker_mcp"
    ),
)

from client import (
    MoonrakerClient,
    MoonrakerError,
    read_response_body,
    validate_base_url,
    validate_filename,
)
from policy import (
    OPTIONAL_PROFILES,
    WRITE_TOOLS,
    PolicyError,
    allowed_tools,
    authorize_call,
)
from protocol import handle_message
from tools import TOOLS, normalize_filament_slots, normalize_print_status


def run(coro):
    return asyncio.run(coro)


class FakeTransport:
    """Maps (method, path-prefix) to (status, payload) fixtures."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    async def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        for (route_method, fragment), (status, payload) in self.routes.items():
            if method == route_method and fragment in url:
                if isinstance(payload, (dict, list)):
                    return status, json.dumps(payload).encode()
                return status, payload
        return 404, b'{"error": "not found"}'


def make_client(routes, api_key=""):
    transport = FakeTransport(routes)
    return MoonrakerClient(transport, "http://printer.local:7125", api_key), transport


SERVER_INFO = {
    "result": {
        "moonraker_version": "v0.9.3-1",
        "klippy_connected": True,
        "klippy_state": "ready",
        "api_version_string": "1.5.0",
        "components": ["history", "spoolman"],
        "warnings": ["secret-ish diagnostic"],
    }
}


class ChunkedContent:
    """aiohttp StreamReader stand-in yielding preset chunks."""

    def __init__(self, chunks):
        self.chunks = chunks

    async def iter_chunked(self, size):
        for chunk in self.chunks:
            yield chunk


class TransportTests(unittest.TestCase):
    def test_read_response_body_accumulates_chunks(self):
        payload = json.dumps(SERVER_INFO).encode()
        chunks = [payload[:5], payload[5:40], payload[40:]]
        raw = run(read_response_body(ChunkedContent(chunks)))
        self.assertEqual(raw, payload)
        self.assertEqual(json.loads(raw), SERVER_INFO)

    def test_read_response_body_rejects_oversize(self):
        with self.assertRaises(MoonrakerError):
            run(read_response_body(ChunkedContent([b"x" * 8, b"y" * 8]), 10))

    def test_sensors_and_power_404_explain_unavailable(self):
        client, _ = make_client({})
        with self.assertRaisesRegex(MoonrakerError, "sensors component"):
            run(TOOLS["moonraker_sensors_list"]["handler"](client, {}))
        with self.assertRaisesRegex(MoonrakerError, "power component"):
            run(TOOLS["moonraker_power_status"]["handler"](client, {}))


class PolicyTests(unittest.TestCase):
    def test_base_profile_has_five_tools(self):
        self.assertEqual(len(allowed_tools([])), 5)

    def test_all_profiles_have_23_read_only_tools(self):
        allowed = allowed_tools(list(OPTIONAL_PROFILES))
        self.assertEqual(len(allowed), 23)
        self.assertEqual(allowed, frozenset(TOOLS) - WRITE_TOOLS)
        self.assertEqual(len(TOOLS), 31)

    def test_unknown_profile_fails_closed(self):
        with self.assertRaises(PolicyError):
            allowed_tools(["print_start"])

    def test_write_tools_never_authorized_without_permissions(self):
        allowed = allowed_tools(list(OPTIONAL_PROFILES))
        for name in (
            "moonraker_safe_print_start",
            "moonraker_gcode_script",
            "moonraker_power_on",
            "moonraker_emergency_stop",
        ):
            with self.assertRaises(PolicyError):
                authorize_call(name, allowed)


class ValidationTests(unittest.TestCase):
    def test_base_url(self):
        self.assertEqual(
            validate_base_url("http://printer.local:7125/"),
            "http://printer.local:7125",
        )
        for bad in (
            "http://user:pass@printer.local:7125",
            "http://printer.local:7125/path",
            "ftp://printer.local",
            "http://printer.local:7125?x=1",
        ):
            with self.assertRaises(MoonrakerError):
                validate_base_url(bad)

    def test_filename(self):
        self.assertEqual(validate_filename("folder/part.gcode"), "folder/part.gcode")
        for bad in ("../secret.gcode", "/abs.gcode", "a\\b.gcode", "a%2Fb.gcode", ""):
            with self.assertRaises(MoonrakerError):
                validate_filename(bad)


class ToolTests(unittest.TestCase):
    def call(self, routes, name, arguments=None):
        client, transport = make_client(routes)
        return run(TOOLS[name]["handler"](client, arguments or {})), transport

    def test_server_info_filters_diagnostics(self):
        output, _ = self.call(
            {("GET", "/server/info"): (200, SERVER_INFO)}, "moonraker_server_info"
        )
        self.assertEqual(output["klippy_state"], "ready")
        self.assertNotIn("components", output)
        self.assertNotIn("warnings", output)

    def test_connection_status_offline(self):
        async def dead(method, url, headers, body):
            raise OSError("unreachable")

        client = MoonrakerClient(dead, "http://printer.local:7125")
        output = run(TOOLS["moonraker_connection_status"]["handler"](client, {}))
        self.assertEqual(output["state"], "offline_or_unreachable")

    def test_temperature_store_renames_sensors(self):
        payload = {
            "result": {
                "extruder": {"temperatures": [200.0], "targets": [200.0]},
                "my secret sensor": {"temperatures": [21.0]},
            }
        }
        output, _ = self.call(
            {("GET", "/server/temperature_store"): (200, payload)},
            "moonraker_temperature_store",
        )
        self.assertIn("extruder", output)
        self.assertIn("sensor_1", output)
        self.assertNotIn("my secret sensor", output)

    def test_history_list_bounds_and_cleans(self):
        payload = {
            "result": {
                "count": 1,
                "jobs": [
                    {
                        "job_id": "000001",
                        "filename": "part.gcode",
                        "status": "completed",
                        "start_time": 1.0,
                        "end_time": 2.0,
                        "print_duration": 1.0,
                        "total_duration": 1.0,
                        "filament_used": 10.0,
                        "exists": True,
                        "metadata": {"thumbnails": ["big"]},
                    }
                ],
            }
        }
        output, transport = self.call(
            {("GET", "/server/history/list"): (200, payload)},
            "moonraker_history_list",
            {"limit": 5},
        )
        self.assertEqual(output["jobs"][0]["status"], "completed")
        self.assertNotIn("metadata", output["jobs"][0])
        self.assertIn("limit=5", transport.calls[0][1])

    def test_objects_query_filters_paths(self):
        payload = {
            "result": {
                "status": {
                    "print_stats": {
                        "state": "printing",
                        "filename": "part.gcode",
                        "config_path": "/home/pi/printer.cfg",
                    }
                }
            }
        }
        output, _ = self.call(
            {("GET", "/printer/objects/query"): (200, payload)},
            "moonraker_objects_query",
            {"objects": ["print_stats"]},
        )
        self.assertEqual(output["status"]["print_stats"]["state"], "printing")
        self.assertIsNone(output["status"]["print_stats"]["config_path"])

    def test_spoolman_inventory_inner_get_only(self):
        payload = {
            "result": {
                "error": None,
                "response": [
                    {
                        "id": 7,
                        "archived": False,
                        "remaining_weight": 812.345,
                        "used_weight": 187.6,
                        "initial_weight": 1000,
                        "filament": {
                            "name": "PLA",
                            "material": "PLA",
                            "vendor": {"name": "Vendor"},
                            "color_hex": "FF0000",
                        },
                    }
                ],
            }
        }
        output, transport = self.call(
            {("POST", "/server/spoolman/proxy"): (200, payload)},
            "moonraker_spoolman_inventory",
        )
        self.assertEqual(output["spools"][0]["remaining_weight_g"], 812.35)
        body = json.loads(transport.calls[0][3])
        self.assertEqual(body["request_method"], "GET")
        self.assertEqual(body["path"], "/v1/spool")

    def test_power_status_never_switches(self):
        payload = {
            "result": {
                "devices": [
                    {"device": "printer", "status": "on", "type": "gpio", "pin": "x"}
                ]
            }
        }
        output, transport = self.call(
            {("GET", "/machine/device_power/devices"): (200, payload)},
            "moonraker_power_status",
        )
        self.assertEqual(output["devices"][0]["status"], "on")
        self.assertNotIn("pin", output["devices"][0])
        self.assertEqual(transport.calls[0][0], "GET")

    def test_unknown_argument_rejected(self):
        client, _ = make_client({})
        with self.assertRaises(MoonrakerError):
            run(TOOLS["moonraker_server_info"]["handler"](client, {"x": 1}))


class SnapshotTests(unittest.TestCase):
    def status(self, state="paused", detected=False):
        return {
            "print_stats": {
                "state": state,
                "filename": "part.gcode",
                "print_duration": 10,
                "total_duration": 12,
                "filament_used": 100,
                "info": {"current_layer": 3, "total_layer": 20},
            },
            "virtual_sdcard": {"progress": 0.25, "is_active": True},
            "display_status": {"progress": 0.3},
            "toolhead": {"extruder": "extruder"},
            "filament_motion_sensor e0_filament": {
                "enabled": True,
                "filament_detected": detected,
            },
            "filament_detect": {
                "info": [
                    {
                        "MAIN_TYPE": "PLA",
                        "SUB_TYPE": "Basic",
                        "MANUFACTURER": "Vendor",
                        "ARGB_COLOR": 0xFFFF0000,
                    }
                ]
                * 4,
                "state": [1, 0, 0, 0],
            },
        }

    def test_possible_runout_is_not_confirmed_cause(self):
        output = normalize_print_status(self.status())
        self.assertTrue(output["filament_alert"]["possible_runout"])
        self.assertFalse(output["filament_alert"]["cause_confirmed"])
        self.assertEqual(output["active_tool"], "T0")

    def test_filament_slots_hide_nfc(self):
        output = normalize_filament_slots(self.status())
        self.assertEqual(output["slots"][0]["color_hex"], "FF0000")
        self.assertNotIn("uid", json.dumps(output).lower())


class ProtocolTests(unittest.TestCase):
    def setUp(self):
        self.client, _ = make_client(
            {("GET", "/server/info"): (200, SERVER_INFO)}
        )

    def test_initialize_negotiates(self):
        response = run(
            handle_message(
                self.client,
                allowed_tools([]),
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-11-25"},
                },
            )
        )
        self.assertEqual(response["result"]["protocolVersion"], "2025-06-18")

    def test_tools_list_respects_profiles(self):
        response = run(
            handle_message(
                self.client,
                allowed_tools([]),
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            )
        )
        names = {tool["name"] for tool in response["result"]["tools"]}
        self.assertEqual(len(names), 5)
        self.assertNotIn("moonraker_history_list", names)

    def test_tools_call_denied_without_profile(self):
        response = run(
            handle_message(
                self.client,
                allowed_tools([]),
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {"name": "moonraker_history_list", "arguments": {}},
                },
            )
        )
        self.assertTrue(response["result"]["isError"])

    def test_tools_call_success(self):
        response = run(
            handle_message(
                self.client,
                allowed_tools([]),
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "moonraker_connection_status", "arguments": {}},
                },
            )
        )
        self.assertFalse(response["result"]["isError"])
        self.assertEqual(
            response["result"]["structuredContent"]["state"], "online"
        )

    def test_notification_has_no_response(self):
        response = run(
            handle_message(
                self.client,
                allowed_tools([]),
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
            )
        )
        self.assertIsNone(response)


class PackagingTests(unittest.TestCase):
    """HACS must show real versions: zip_release asset, matching versions."""

    def test_hacs_zip_release_packaging(self):
        root = Path(__file__).resolve().parents[1]
        hacs = json.loads((root / "hacs.json").read_text(encoding="utf-8"))
        self.assertIs(hacs["zip_release"], True)
        self.assertEqual(hacs["filename"], "moonraker_mcp.zip")
        manifest = json.loads(
            (root / "custom_components/moonraker_mcp/manifest.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(manifest["domain"], "moonraker_mcp")
        from const import VERSION

        self.assertEqual(manifest["version"], VERSION)


if __name__ == "__main__":
    unittest.main()
