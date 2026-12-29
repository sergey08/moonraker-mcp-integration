"""Offline Safe Print (phase B) tests.

No Home Assistant, printer or network: Moonraker is a stateful fake
transport, the journal and staging use temporary directories, and no
physical command can leave this process.
"""

import asyncio
import base64
import hashlib
import json
import sys
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

sys.path.insert(
    0,
    str(
        Path(__file__).resolve().parents[1]
        / "custom_components"
        / "moonraker_mcp"
    ),
)

import client as client_module
from client import MoonrakerClient, MoonrakerError
from policy import (
    PolicyError,
    allowed_tools,
    authorize_call,
    resolve_write_permissions,
    selection_from_write_permissions,
    write_permissions_from_selection,
    write_tools_for,
)
from protocol import handle_message
from safe_print import (
    OperationJournal,
    SafePrintContext,
    SafePrintError,
    abort_staged_chunk,
    cleanup_stale_parts,
    execute_print_action,
    read_staged_gcode,
    stage_chunk,
    validate_operation_id,
)
from tools import TOOLS, public_definitions

ALL_WRITE = {
    "enable_write_actions": True,
    "allow_print_start": True,
    "allow_print_pause": True,
    "allow_print_resume": True,
    "allow_print_cancel": True,
    "allow_gcode_upload": True,
}


def run(coro):
    return asyncio.run(coro)


def state_payload(state="standby", filename="part.gcode", detected=(True,) * 4):
    status = {
        "webhooks": {"state": "ready"},
        "print_stats": {"state": state, "filename": filename},
        "toolhead": {"extruder": "extruder"},
    }
    for index in range(4):
        status[f"filament_motion_sensor e{index}_filament"] = {
            "enabled": True,
            "filament_detected": detected[index],
        }
    return {"result": {"status": status}}


class StatefulTransport:
    """Records every call; print POSTs can be made to time out."""

    def __init__(self, state="standby", filename="part.gcode",
                 detected=(True,) * 4, post_timeout=False, metadata_size=1234):
        self.state = state
        self.filename = filename
        self.detected = detected
        self.post_timeout = post_timeout
        self.metadata_size = metadata_size
        self.calls = []
        self.posts = []

    async def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        if method == "GET" and "/printer/objects/query" in url:
            payload = state_payload(self.state, self.filename, self.detected)
            return 200, json.dumps(payload).encode()
        if method == "GET" and "/server/files/metadata" in url:
            return 200, json.dumps(
                {"result": {"size": self.metadata_size, "filename": self.filename}}
            ).encode()
        if method == "GET" and "/server/info" in url:
            return 200, json.dumps(
                {"result": {"moonraker_version": "v0.9.3", "klippy_state": "ready"}}
            ).encode()
        if method == "POST" and "/server/files/upload" in url:
            self.posts.append(url)
            # Extract the multipart filename like Moonraker would report.
            name = body.split(b'filename="', 1)[1].split(b'"', 1)[0].decode()
            # Moonraker answers /server/files/upload with 201 Created
            # and a bare payload (verified live on the Snapmaker U1).
            return 201, json.dumps(
                {
                    "action": "create_file",
                    "item": {"path": name, "root": "gcodes", "size": 1},
                    "print_started": False,
                    "print_queued": False,
                }
            ).encode()
        if method == "POST" and "/printer/print/" in url:
            self.posts.append(url)
            if self.post_timeout:
                # The command reached the printer but the ACK was lost.
                if url.endswith("/resume"):
                    self.state = "printing"
                raise TimeoutError("ack lost")
            action = url.rsplit("/", 1)[-1].split("?")[0]
            self.state = {
                "start": "printing",
                "pause": "paused",
                "resume": "printing",
                "cancel": "cancelled",
            }[action]
            return 200, b'{"result": "ok"}'
        return 404, b'{"error": "not found"}'


def make_context(tmp, transport):
    client = MoonrakerClient(transport, "http://printer.local:7125")
    context = SafePrintContext(
        client=client,
        journal=OperationJournal(Path(tmp) / "operations.sqlite3"),
        staging_dir=Path(tmp) / "staging",
        write_enabled=True,
    )
    return client, context


def call_tool(context, name, arguments):
    return run(TOOLS[name]["handler"](context.client, arguments, context))


class PolicyWriteTests(unittest.TestCase):
    def test_no_permissions_no_write_tools(self):
        self.assertEqual(write_tools_for(None), frozenset())
        self.assertEqual(write_tools_for({}), frozenset())
        allowed = allowed_tools([], {})
        self.assertEqual(len(allowed), 5)
        for name in (
            "moonraker_safe_print_start",
            "moonraker_safe_gcode_upload",
            "moonraker_safe_print_operation_status",
        ):
            with self.assertRaises(PolicyError):
                authorize_call(name, allowed)

    def test_master_switch_required(self):
        perms = dict(ALL_WRITE, enable_write_actions=False)
        self.assertEqual(write_tools_for(perms), frozenset())

    def test_individual_permissions(self):
        perms = {"enable_write_actions": True, "allow_print_pause": True}
        tools = write_tools_for(perms)
        self.assertEqual(
            tools,
            frozenset(
                ("moonraker_safe_print_pause",
                 "moonraker_safe_print_operation_status")
            ),
        )
        perms = {"enable_write_actions": True, "allow_gcode_upload": True}
        tools = write_tools_for(perms)
        self.assertEqual(len(tools), 3)
        self.assertNotIn("moonraker_safe_print_operation_status", tools)

    def test_all_permissions_give_eight_tools(self):
        tools = write_tools_for(ALL_WRITE)
        self.assertEqual(len(tools), 8)
        allowed = allowed_tools([], ALL_WRITE)
        self.assertEqual(len(allowed), 13)
        names = {d["name"] for d in public_definitions(allowed)}
        self.assertTrue(tools.issubset(names))

    def test_unknown_or_non_bool_permission_fails_closed(self):
        for bad in (
            {"enable_write_actions": True, "allow_everything": True},
            {"enable_write_actions": "yes"},
            {"allow_print_start": 1},
            ["enable_write_actions"],
        ):
            with self.assertRaises(PolicyError):
                write_tools_for(bad)

    def test_checkbox_selection_round_trip(self):
        selection = ["enable_write_actions", "allow_print_pause"]
        perms = write_permissions_from_selection(selection)
        self.assertTrue(perms["enable_write_actions"])
        self.assertTrue(perms["allow_print_pause"])
        self.assertFalse(perms["allow_print_start"])
        self.assertEqual(selection_from_write_permissions(perms), selection)
        self.assertEqual(len(write_tools_for(perms)), 2)

    def test_legacy_boolean_options_migrate(self):
        legacy = {"enable_write_actions": True, "allow_gcode_upload": True}
        perms = resolve_write_permissions(legacy)
        self.assertEqual(
            selection_from_write_permissions(perms),
            ["enable_write_actions", "allow_gcode_upload"],
        )
        self.assertEqual(len(write_tools_for(perms)), 3)
        # New selection wins over stale booleans, including empty = off.
        self.assertEqual(
            write_tools_for(
                resolve_write_permissions(
                    {**legacy, "safe_print_permissions": []}
                )
            ),
            frozenset(),
        )

    def test_unknown_selection_fails_closed(self):
        for bad in (["allow_everything"], "enable_write_actions", [True]):
            with self.assertRaises(PolicyError):
                write_permissions_from_selection(bad)

    def test_write_annotations_are_not_read_only(self):
        for name in write_tools_for(ALL_WRITE):
            if name.endswith("operation_status"):
                continue
            self.assertFalse(TOOLS[name]["annotations"]["readOnlyHint"], name)


class JournalTests(unittest.TestCase):
    def test_reserve_replay_and_fingerprint(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = OperationJournal(Path(tmp) / "ops.sqlite3")
            op = str(uuid.uuid4())
            fresh, saved = journal.reserve(op, "fp1")
            self.assertTrue(fresh)
            self.assertIsNone(saved)
            # Replay before finish: pending, never a second reservation.
            fresh, saved = journal.reserve(op, "fp1")
            self.assertFalse(fresh)
            self.assertIsNone(saved)
            self.assertEqual(journal.lookup(op)["status"], "pending_or_unknown")
            journal.finish(op, {"accepted": True})
            fresh, saved = journal.reserve(op, "fp1")
            self.assertFalse(fresh)
            self.assertEqual(saved, {"accepted": True})
            # Same ID, different arguments: refused.
            with self.assertRaises(SafePrintError):
                journal.reserve(op, "fp2")
            # Result is immutable.
            journal.finish(op, {"accepted": False})
            self.assertEqual(
                journal.lookup(op)["original_result"], {"accepted": True}
            )

    def test_lookup_missing_and_invalid_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = OperationJournal(Path(tmp) / "ops.sqlite3")
            self.assertEqual(
                journal.lookup(str(uuid.uuid4()))["status"], "not_found"
            )
            for bad in ("not-a-uuid", str(uuid.uuid1()), 42, None):
                with self.assertRaises(SafePrintError):
                    validate_operation_id(bad)

    def test_capacity_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            journal = OperationJournal(Path(tmp) / "ops.sqlite3", capacity=1)
            journal.reserve(str(uuid.uuid4()), "fp")
            with self.assertRaises(SafePrintError):
                journal.reserve(str(uuid.uuid4()), "fp")


class PrintActionTests(unittest.TestCase):
    def test_start_happy_path_with_preflight(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = StatefulTransport(state="standby")
            _, context = make_context(tmp, transport)
            op = str(uuid.uuid4())
            result = call_tool(context, "moonraker_safe_print_start", {
                "confirmation": "CONFIRM_START",
                "filename": "part.gcode",
                "operation_id": op,
            })
            self.assertTrue(result["accepted"])
            self.assertFalse(result["replayed"])
            self.assertEqual(result["preflight"]["size_bytes"], 1234)
            self.assertEqual(
                result["preflight"]["filament"]["detected_slots"],
                ["T0", "T1", "T2", "T3"],
            )
            self.assertEqual(len(transport.posts), 1)
            # Replay returns the original result without a second POST.
            replay = call_tool(context, "moonraker_safe_print_start", {
                "confirmation": "CONFIRM_START",
                "filename": "part.gcode",
                "operation_id": op,
            })
            self.assertTrue(replay["replayed"])
            self.assertTrue(replay["accepted"])
            self.assertEqual(len(transport.posts), 1)

    def test_start_refused_when_printing_and_journaled(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = StatefulTransport(state="printing")
            _, context = make_context(tmp, transport)
            result = call_tool(context, "moonraker_safe_print_start", {
                "confirmation": "CONFIRM_START",
                "filename": "part.gcode",
                "operation_id": str(uuid.uuid4()),
            })
            self.assertFalse(result["accepted"])
            self.assertEqual(result["outcome"], "unconfirmed")
            self.assertEqual(transport.posts, [])

    def test_start_refused_without_any_filament(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = StatefulTransport(detected=(False,) * 4)
            _, context = make_context(tmp, transport)
            result = call_tool(context, "moonraker_safe_print_start", {
                "confirmation": "CONFIRM_START",
                "filename": "part.gcode",
                "operation_id": str(uuid.uuid4()),
            })
            self.assertFalse(result["accepted"])
            self.assertIn("No filament", result["reason"])
            self.assertEqual(transport.posts, [])

    def test_start_one_empty_slot_does_not_block(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = StatefulTransport(detected=(True, True, False, False))
            _, context = make_context(tmp, transport)
            result = call_tool(context, "moonraker_safe_print_start", {
                "confirmation": "CONFIRM_START",
                "filename": "part.gcode",
                "operation_id": str(uuid.uuid4()),
            })
            self.assertTrue(result["accepted"])

    def test_pause_resume_cancel_state_gates(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = StatefulTransport(state="printing")
            _, context = make_context(tmp, transport)
            pause = call_tool(context, "moonraker_safe_print_pause", {
                "confirmation": "CONFIRM_PAUSE",
                "operation_id": str(uuid.uuid4()),
            })
            self.assertTrue(pause["accepted"])
            resume = call_tool(context, "moonraker_safe_print_resume", {
                "confirmation": "CONFIRM_RESUME",
                "operation_id": str(uuid.uuid4()),
            })
            self.assertTrue(resume["accepted"])
            # Cancel requires the exact current filename.
            wrong = call_tool(context, "moonraker_safe_print_cancel", {
                "confirmation": "CONFIRM_CANCEL",
                "expected_filename": "other.gcode",
                "operation_id": str(uuid.uuid4()),
            })
            self.assertFalse(wrong["accepted"])
            cancel = call_tool(context, "moonraker_safe_print_cancel", {
                "confirmation": "CONFIRM_CANCEL",
                "expected_filename": "part.gcode",
                "operation_id": str(uuid.uuid4()),
            })
            self.assertTrue(cancel["accepted"])
            self.assertEqual(len(transport.posts), 3)

    def test_confirmation_and_arguments_validated_before_journal(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = StatefulTransport(state="printing")
            _, context = make_context(tmp, transport)
            op = str(uuid.uuid4())
            with self.assertRaises(SafePrintError):
                call_tool(context, "moonraker_safe_print_pause", {
                    "confirmation": "CONFIRM_RESUME",
                    "operation_id": op,
                })
            # Nothing was reserved for the rejected call.
            self.assertEqual(context.journal.lookup(op)["status"], "not_found")
            with self.assertRaises(SafePrintError):
                call_tool(context, "moonraker_safe_print_pause", {
                    "confirmation": "CONFIRM_PAUSE",
                    "operation_id": op,
                    "extra": True,
                })

    def test_resume_lost_response_observed_not_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = StatefulTransport(state="paused", post_timeout=True)
            client, context = make_context(tmp, transport)
            result = run(execute_print_action(
                client, "resume", "CONFIRM_RESUME",
                observation_seconds=1.0, observation_attempts=3,
                sleep=lambda _: asyncio.sleep(0),
            ))
            self.assertFalse(result["accepted"])
            self.assertEqual(result["outcome"], "response_lost_state_changed")
            self.assertEqual(result["observed_state"], "printing")
            self.assertEqual(len(transport.posts), 1)

    def test_start_lost_response_is_unconfirmed(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = StatefulTransport(state="standby", post_timeout=True)
            _, context = make_context(tmp, transport)
            result = call_tool(context, "moonraker_safe_print_start", {
                "confirmation": "CONFIRM_START",
                "filename": "part.gcode",
                "operation_id": str(uuid.uuid4()),
            })
            self.assertFalse(result["accepted"])
            self.assertEqual(result["outcome"], "unconfirmed")
            self.assertEqual(len(transport.posts), 1)

    def test_operation_status_immutable_with_observation(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = StatefulTransport(state="printing")
            _, context = make_context(tmp, transport)
            op = str(uuid.uuid4())
            call_tool(context, "moonraker_safe_print_pause", {
                "confirmation": "CONFIRM_PAUSE",
                "operation_id": op,
            })
            status = call_tool(
                context, "moonraker_safe_print_operation_status",
                {"operation_id": op},
            )
            self.assertEqual(status["status"], "recorded")
            self.assertTrue(status["original_result"]["accepted"])
            self.assertEqual(status["current_observation"]["state"], "paused")
            self.assertFalse(status["current_observation"]["causality_confirmed"])
            missing = call_tool(
                context, "moonraker_safe_print_operation_status",
                {"operation_id": str(uuid.uuid4())},
            )
            self.assertEqual(missing["status"], "not_found")


class StagingTests(unittest.TestCase):
    def stage(self, directory, content, name="part.gcode"):
        digest = hashlib.sha256(content).hexdigest()
        chunks = [content[i:i + 8192] for i in range(0, len(content), 8192)]
        offset = 0
        result = None
        for index, chunk in enumerate(chunks):
            result = stage_chunk(
                name, digest, offset,
                base64.b64encode(chunk).decode(),
                final=index == len(chunks) - 1,
                directory=directory,
            )
            offset += len(chunk)
        return digest, result

    def test_stage_roundtrip_and_read_back(self):
        with tempfile.TemporaryDirectory() as tmp:
            content = b"G28\n" * 5000  # > one chunk
            digest, result = self.stage(Path(tmp) / "staging", content)
            self.assertTrue(result["complete"])
            self.assertEqual(result["received_bytes"], len(content))
            self.assertEqual(
                read_staged_gcode("part.gcode", digest, Path(tmp) / "staging"),
                content,
            )

    def test_out_of_order_and_hash_mismatch_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "staging"
            content = b"G28\n"
            digest = hashlib.sha256(content).hexdigest()
            with self.assertRaises(SafePrintError):
                stage_chunk("part.gcode", digest, 10,
                            base64.b64encode(content).decode(),
                            final=True, directory=directory)
            wrong = hashlib.sha256(b"other").hexdigest()
            with self.assertRaises(SafePrintError):
                stage_chunk("part.gcode", wrong, 0,
                            base64.b64encode(content).decode(),
                            final=True, directory=directory)

    def test_binary_and_bad_names_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "staging"
            content = b"G28\x00\n"
            digest = hashlib.sha256(content).hexdigest()
            with self.assertRaises(SafePrintError):
                stage_chunk("part.gcode", digest, 0,
                            base64.b64encode(content).decode(),
                            final=True, directory=directory)
            for bad in ("../part.gcode", "sub/part.gcode", "part.txt"):
                with self.assertRaises(SafePrintError):
                    stage_chunk(bad, digest, 0,
                                base64.b64encode(b"G28\n").decode(),
                                final=True, directory=directory)

    def test_abort_only_unfinished_and_cleanup_stale(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp) / "staging"
            content = b"G28\n" * 3000
            digest = hashlib.sha256(content).hexdigest()
            stage_chunk("part.gcode", digest, 0,
                        base64.b64encode(content[:8192]).decode(),
                        final=False, directory=directory)
            result = abort_staged_chunk("part.gcode", digest, directory)
            self.assertTrue(result["aborted"])
            with self.assertRaises(SafePrintError):
                abort_staged_chunk("part.gcode", digest, directory)
            # Fresh parts survive housekeeping.
            stage_chunk("part.gcode", digest, 0,
                        base64.b64encode(content[:8192]).decode(),
                        final=False, directory=directory)
            self.assertEqual(
                cleanup_stale_parts(7 * 24 * 60 * 60, directory),
                {"removed_parts": 0},
            )


class UploadTests(unittest.TestCase):
    def test_stage_then_upload_never_prints_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = StatefulTransport()
            _, context = make_context(tmp, transport)
            content = b"; test\nG28\n" * 2000
            digest = hashlib.sha256(content).hexdigest()
            offset = 0
            chunks = [content[i:i + 8192] for i in range(0, len(content), 8192)]
            for index, chunk in enumerate(chunks):
                result = call_tool(context, "moonraker_safe_gcode_stage_chunk", {
                    "filename": "part.gcode",
                    "sha256": digest,
                    "offset": offset,
                    "chunk_b64": base64.b64encode(chunk).decode(),
                    "final": index == len(chunks) - 1,
                    "confirmation": "CONFIRM_STAGE",
                })
                offset += len(chunk)
            self.assertTrue(result["complete"])
            uploaded = call_tool(context, "moonraker_safe_gcode_upload", {
                "filename": "part.gcode",
                "sha256": digest,
                "confirmation": "CONFIRM_UPLOAD",
            })
            self.assertTrue(uploaded["uploaded"])
            self.assertFalse(uploaded["print_requested"])
            self.assertTrue(uploaded["staged_copy_removed"])
            upload_calls = [
                c for c in transport.calls if "/server/files/upload" in c[1]
            ]
            self.assertEqual(len(upload_calls), 1)
            self.assertIn(b'name="print"\r\n\r\nfalse', upload_calls[0][3])
            # No print endpoint was touched.
            self.assertFalse(
                any("/printer/print/" in c[1] for c in transport.calls)
            )

    def test_upload_accepts_legacy_200(self):
        content = b"; legacy\n"
        digest = hashlib.sha256(content).hexdigest()
        async def transport(method, url, headers, body):
            return 200, json.dumps(
                {"result": {"root": "gcodes", "item": {"path": "part.gcode"}}}
            ).encode()
        client = MoonrakerClient(transport, "http://printer.local:7125")
        result = run(client.upload_gcode("part.gcode", content, digest))
        self.assertTrue(result["uploaded"])

    def test_upload_preparation_runs_off_event_loop(self):
        content = b"; threaded\n"
        digest = hashlib.sha256(content).hexdigest()
        seen = {}
        original = client_module._prepare_upload

        def recording_prepare(*args):
            seen["thread"] = threading.get_ident()
            return original(*args)

        async def transport(method, url, headers, body):
            return 201, json.dumps(
                {"root": "gcodes", "item": {"path": "part.gcode"}}
            ).encode()

        client_module._prepare_upload = recording_prepare
        try:
            client = MoonrakerClient(transport, "http://printer.local:7125")
            result = run(client.upload_gcode("part.gcode", content, digest))
        finally:
            client_module._prepare_upload = original
        self.assertTrue(result["uploaded"])
        self.assertIn("thread", seen)
        self.assertNotEqual(seen["thread"], threading.get_ident())

    def test_upload_without_staged_file_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = StatefulTransport()
            _, context = make_context(tmp, transport)
            with self.assertRaises(MoonrakerError):
                call_tool(context, "moonraker_safe_gcode_upload", {
                    "filename": "part.gcode",
                    "sha256": "a" * 64,
                    "confirmation": "CONFIRM_UPLOAD",
                })
            self.assertEqual(transport.posts, [])


class ProtocolWriteTests(unittest.TestCase):
    def message(self, name, arguments):
        return {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        }

    def test_write_call_denied_without_permission(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = StatefulTransport(state="printing")
            client, context = make_context(tmp, transport)
            allowed = allowed_tools([], {})
            response = run(handle_message(
                client, allowed,
                self.message("moonraker_safe_print_pause", {
                    "confirmation": "CONFIRM_PAUSE",
                    "operation_id": str(uuid.uuid4()),
                }),
                context,
            ))
            self.assertTrue(response["result"]["isError"])
            self.assertEqual(transport.posts, [])

    def test_write_call_allowed_with_permission(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = StatefulTransport(state="printing")
            client, context = make_context(tmp, transport)
            allowed = allowed_tools([], ALL_WRITE)
            response = run(handle_message(
                client, allowed,
                self.message("moonraker_safe_print_pause", {
                    "confirmation": "CONFIRM_PAUSE",
                    "operation_id": str(uuid.uuid4()),
                }),
                context,
            ))
            self.assertFalse(response["result"]["isError"])
            self.assertTrue(response["result"]["structuredContent"]["accepted"])

    def test_version_reports_safe_print_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            transport = StatefulTransport()
            client, context = make_context(tmp, transport)
            output = run(TOOLS["moonraker_mcp_version"]["handler"](
                client, {}, context
            ))
            self.assertEqual(output["integration_version"], "0.3.2")
            self.assertFalse(output["read_only"])
            self.assertTrue(output["safe_print_enabled"])
            output = run(TOOLS["moonraker_mcp_version"]["handler"](client, {}))
            self.assertTrue(output["read_only"])


if __name__ == "__main__":
    unittest.main()
