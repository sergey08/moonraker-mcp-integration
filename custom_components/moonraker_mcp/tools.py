"""Moonraker MCP tools: 23 read-only tools plus 8 Safe Print writes.

Fifteen read tools are ported from the add-on's own Python modules; the
rest replace the former Go upstream binary with bounded REST reads and
the same privacy filtering: no hostnames, absolute paths, NFC
identifiers, free-form diagnostics or arbitrary fields are forwarded.

The Safe Print write tools (phase B) live in ``safe_print.py`` and are
only exposed when the master switch and their individual permission
are enabled; see ``policy.py``.
"""

import math
import re
import urllib.parse

try:  # Home Assistant package import
    from .client import (
        MAX_PREVIEW_BYTES,
        MoonrakerError,
        safe_number,
        safe_text,
        safe_version,
        validate_filename,
    )
    from .const import VERSION
    from .safe_print import (
        tool_safe_gcode_abort_stage,
        tool_safe_gcode_stage_chunk,
        tool_safe_gcode_upload,
        tool_safe_print_cancel,
        tool_safe_print_operation_status,
        tool_safe_print_pause,
        tool_safe_print_resume,
        tool_safe_print_start,
    )
except ImportError:  # Offline tests import the modules directly
    from client import (
        MAX_PREVIEW_BYTES,
        MoonrakerError,
        safe_number,
        safe_text,
        safe_version,
        validate_filename,
    )

    from safe_print import (
        tool_safe_gcode_abort_stage,
        tool_safe_gcode_stage_chunk,
        tool_safe_gcode_upload,
        tool_safe_print_cancel,
        tool_safe_print_operation_status,
        tool_safe_print_pause,
        tool_safe_print_resume,
        tool_safe_print_start,
    )

    VERSION = "0.2.0-beta.2"

KLIPPY_STATES = ("ready", "startup", "shutdown", "error", "disconnected")
PRINT_STATES = ("standby", "printing", "paused", "complete", "cancelled", "error")
OBJECT_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_ .\-]{0,79}$")
SENSOR_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_ .\-]{0,79}$")


def _no_args(arguments):
    if arguments:
        raise MoonrakerError("This tool takes no arguments")
    return {}


def _only_args(arguments, allowed, required=()):
    if not isinstance(arguments, dict):
        raise MoonrakerError("Invalid tool arguments")
    if set(arguments) - set(allowed):
        raise MoonrakerError("Unknown tool argument")
    for name in required:
        if name not in arguments:
            raise MoonrakerError(f"Missing required argument: {name}")
    return arguments


def _bounded_int(value, name, minimum, maximum, default):
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise MoonrakerError(f"Invalid {name}")
    if not minimum <= value <= maximum:
        raise MoonrakerError(f"Invalid {name}")
    return value


# --- Base profile -------------------------------------------------------


async def tool_mcp_version(client, arguments, context=None):
    _no_args(arguments)
    write_enabled = bool(context is not None and context.write_enabled)
    result = {
        "integration_version": VERSION,
        "read_only": not write_enabled,
        "safe_print_enabled": write_enabled,
    }
    try:
        info = await client.get_result("/server/info")
    except MoonrakerError:
        result["state"] = "offline_or_unreachable"
        return result
    if isinstance(info, dict):
        version = safe_version(info.get("moonraker_version"))
        if version:
            result["moonraker_version"] = version
    return result


async def tool_server_info(client, arguments):
    _no_args(arguments)
    try:
        info = await client.get_result("/server/info")
    except MoonrakerError as exc:
        return {"state": _error_state(exc)}
    if not isinstance(info, dict):
        return {"state": "unavailable"}
    result = {}
    version = safe_version(info.get("moonraker_version"))
    if version:
        result["moonraker_version"] = version
    if isinstance(info.get("klippy_connected"), bool):
        result["klippy_connected"] = info["klippy_connected"]
    if info.get("klippy_state") in KLIPPY_STATES:
        result["klippy_state"] = info["klippy_state"]
    api = info.get("api_version_string")
    if (
        isinstance(api, str)
        and 0 < len(api) <= 32
        and api.isascii()
        and all(char.isdigit() or char == "." for char in api)
    ):
        result["api_version_string"] = api
    return result or {"state": "unavailable"}


async def tool_printer_info(client, arguments):
    _no_args(arguments)
    try:
        info = await client.get_result("/printer/info")
    except MoonrakerError as exc:
        return {"state": _error_state(exc)}
    if not isinstance(info, dict):
        return {"state": "unavailable"}
    state = info.get("state")
    result = {"state": state if state in KLIPPY_STATES else "unknown"}
    version = safe_version(info.get("software_version"), maximum=100)
    if version:
        result["software_version"] = version
    return result


async def tool_temperature_store(client, arguments):
    _no_args(arguments)
    try:
        source = await client.get_result(
            "/server/temperature_store", max_bytes=256 * 1024
        )
    except MoonrakerError as exc:
        return {"state": _error_state(exc)}
    if not isinstance(source, dict) or len(source) > 32:
        return {"state": "unavailable"}
    result = {}
    unnamed = 0
    for key, series in sorted(source.items()):
        if not isinstance(key, str) or not isinstance(series, dict):
            return {"state": "unavailable"}
        if re.fullmatch(r"extruder[0-9]{0,2}|heater_bed", key):
            visible = key
        else:
            unnamed += 1
            visible = f"sensor_{unnamed}"
        if visible in result:
            return {"state": "unavailable"}
        public = {}
        for field in ("temperatures", "targets", "powers"):
            values = series.get(field)
            if values is None:
                continue
            if not isinstance(values, list) or len(values) > 2400:
                return {"state": "unavailable"}
            last = values[-120:]
            if not all(
                type(value) in (int, float)
                and math.isfinite(value)
                and -100000 <= value <= 100000
                for value in last
            ):
                return {"state": "unavailable"}
            public[field] = last
        if public:
            result[visible] = public
    return result or {"state": "unavailable"}


async def tool_connection_status(client, arguments):
    _no_args(arguments)
    try:
        info = await client.get_result("/server/info")
    except MoonrakerError as exc:
        if "authentication" in str(exc):
            return {
                "state": "authentication_error",
                "message": "Moonraker responde, pero rechaza la autenticacion.",
            }
        return {
            "state": "offline_or_unreachable",
            "message": (
                "No se puede contactar con Moonraker. La impresora podria "
                "estar apagada o desconectada; comprueba su alimentacion "
                "y la red."
            ),
        }
    if not isinstance(info, dict):
        return {"state": "unavailable", "message": "Moonraker devolvio una respuesta no valida."}
    klippy = info.get("klippy_state")
    if klippy == "ready":
        return {
            "state": "online",
            "klippy_state": "ready",
            "message": "La impresora esta encendida y Moonraker responde.",
        }
    return {
        "state": "not_ready",
        "klippy_state": klippy if klippy in KLIPPY_STATES else "unknown",
        "message": "Moonraker responde, pero Klippy no esta listo.",
    }


def _error_state(exc):
    if "authentication" in str(exc):
        return "authentication_error"
    if "unreachable" in str(exc):
        return "offline_or_unreachable"
    return "unavailable"


# --- Optional read-only profiles ---------------------------------------


async def tool_jobqueue_status(client, arguments):
    _no_args(arguments)
    data = await client.get_result("/server/job_queue/status")
    if not isinstance(data, dict):
        raise MoonrakerError("Unexpected job queue response")
    jobs = data.get("queued_jobs")
    if not isinstance(jobs, list) or len(jobs) > 100:
        raise MoonrakerError("Unexpected job queue response")
    cleaned = []
    for job in jobs:
        if not isinstance(job, dict):
            raise MoonrakerError("Unexpected job queue entry")
        cleaned.append(
            {
                "filename": safe_text(job.get("filename")),
                "job_id": safe_text(job.get("job_id"), 64),
                "time_added": safe_number(job.get("time_added"), 0),
                "time_in_queue": safe_number(job.get("time_in_queue"), 0),
            }
        )
    state = data.get("queue_state")
    return {
        "queue_state": state if state in ("ready", "loading", "starting", "paused") else "unknown",
        "queued_jobs": cleaned,
    }


async def tool_files_list(client, arguments):
    _no_args(arguments)
    data = await client.get_result("/server/files/list", {"root": "gcodes"})
    if not isinstance(data, list) or len(data) > 1000:
        raise MoonrakerError("Unexpected file list response")
    files = []
    for entry in data:
        if not isinstance(entry, dict):
            raise MoonrakerError("Unexpected file list entry")
        files.append(
            {
                "path": safe_text(entry.get("path"), 512),
                "size": safe_number(entry.get("size"), 0),
                "modified": safe_number(entry.get("modified"), 0),
                "permissions": safe_text(entry.get("permissions"), 8),
            }
        )
    return {"count": len(files), "files": files}


_METADATA_FIELDS = (
    "size",
    "modified",
    "slicer",
    "slicer_version",
    "estimated_time",
    "filament_total",
    "filament_weight_total",
    "object_height",
    "layer_height",
    "first_layer_height",
    "first_layer_extr_temp",
    "first_layer_bed_temp",
    "nozzle_diameter",
    "filament_name",
    "filament_type",
    "gcode_start_byte",
    "gcode_end_byte",
)


async def tool_files_metadata(client, arguments):
    args = _only_args(arguments, ("filename",), ("filename",))
    filename = validate_filename(args["filename"])
    data = await client.get_result(
        "/server/files/metadata", {"filename": filename}
    )
    if not isinstance(data, dict):
        raise MoonrakerError("Unexpected metadata response")
    result = {"filename": filename}
    for field in _METADATA_FIELDS:
        value = data.get(field)
        if isinstance(value, str):
            result[field] = safe_text(value, 120)
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            result[field] = safe_number(value)
    return result


async def tool_files_preview(client, arguments):
    args = _only_args(arguments, ("filename",), ("filename",))
    filename = validate_filename(args["filename"])
    if not filename.lower().endswith((".gcode", ".gco")):
        raise MoonrakerError("Only G-code previews are permitted")
    encoded = "/".join(
        urllib.parse.quote(part, safe="") for part in filename.split("/")
    )
    raw = await client.get_raw(
        f"/server/files/gcodes/{encoded}", max_bytes=MAX_PREVIEW_BYTES
    )
    if b"\x00" in raw:
        raise MoonrakerError("Binary content is not permitted")
    return {
        "filename": filename,
        "preview": raw.decode("utf-8", errors="replace"),
        "max_bytes": MAX_PREVIEW_BYTES,
    }


async def tool_objects_list(client, arguments):
    _no_args(arguments)
    data = await client.get_result("/printer/objects/list")
    objects = data.get("objects") if isinstance(data, dict) else None
    if not isinstance(objects, list) or len(objects) > 1000:
        raise MoonrakerError("Unexpected objects response")
    names = [safe_text(name, 120) for name in objects if isinstance(name, str)]
    return {"count": len(names), "objects": names}


def _sanitize_value(value, depth=0):
    """Bounded recursive filter for Klipper object values.

    Drops strings that look like paths or URLs and caps depth, item
    count and string length, so config-like payloads cannot leak whole.
    """
    if depth > 4:
        return None
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return safe_number(value)
    if isinstance(value, str):
        if "/" in value or "\\" in value or "://" in value:
            return None
        return safe_text(value, 120)
    if isinstance(value, list):
        return [_sanitize_value(item, depth + 1) for item in value[:100]]
    if isinstance(value, dict):
        result = {}
        for key, item in list(value.items())[:100]:
            if isinstance(key, str) and OBJECT_NAME.match(key):
                result[key] = _sanitize_value(item, depth + 1)
        return result
    return None


async def tool_objects_query(client, arguments):
    args = _only_args(arguments, ("objects",), ("objects",))
    objects = args["objects"]
    if (
        not isinstance(objects, list)
        or not objects
        or len(objects) > 20
        or any(not isinstance(name, str) or not OBJECT_NAME.match(name) for name in objects)
    ):
        raise MoonrakerError("Invalid object names")
    path = "/printer/objects/query?" + "&".join(
        urllib.parse.quote(name, safe="") for name in objects
    )
    data = await client.get_result(path)
    status = data.get("status") if isinstance(data, dict) else None
    if not isinstance(status, dict):
        raise MoonrakerError("Unexpected objects query response")
    return {
        "status": {
            name: _sanitize_value(status.get(name))
            for name in objects
            if name in status
        }
    }


def _clean_history_job(job):
    if not isinstance(job, dict):
        raise MoonrakerError("Unexpected history entry")
    status = job.get("status")
    return {
        "job_id": safe_text(job.get("job_id"), 64),
        "filename": safe_text(job.get("filename"), 512),
        "status": status
        if status
        in ("completed", "cancelled", "error", "in_progress", "klippy_shutdown", "klippy_disconnect", "server_exit")
        else "unknown",
        "start_time": safe_number(job.get("start_time"), 0),
        "end_time": safe_number(job.get("end_time"), 0),
        "print_duration": safe_number(job.get("print_duration"), 0),
        "total_duration": safe_number(job.get("total_duration"), 0),
        "filament_used": safe_number(job.get("filament_used"), 0),
        "exists": job.get("exists") if isinstance(job.get("exists"), bool) else None,
    }


async def tool_history_list(client, arguments):
    args = _only_args(arguments, ("limit", "start"))
    limit = _bounded_int(args.get("limit"), "limit", 1, 50, 10)
    start = _bounded_int(args.get("start"), "start", 0, 10000, 0)
    data = await client.get_result(
        "/server/history/list",
        {"limit": limit, "start": start, "order": "desc"},
    )
    if not isinstance(data, dict) or not isinstance(data.get("jobs"), list):
        raise MoonrakerError("Unexpected history response")
    return {
        "count": safe_number(data.get("count"), 0),
        "jobs": [_clean_history_job(job) for job in data["jobs"][:50]],
    }


async def tool_history_job(client, arguments):
    args = _only_args(arguments, ("uid",), ("uid",))
    uid = args["uid"]
    if not isinstance(uid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", uid):
        raise MoonrakerError("Invalid job uid")
    data = await client.get_result("/server/history/job", {"uid": uid})
    job = data.get("job") if isinstance(data, dict) else None
    return _clean_history_job(job)


async def tool_history_totals(client, arguments):
    _no_args(arguments)
    data = await client.get_result("/server/history/totals")
    totals = data.get("job_totals") if isinstance(data, dict) else None
    if not isinstance(totals, dict):
        raise MoonrakerError("Unexpected history totals response")
    fields = (
        "total_jobs",
        "total_time",
        "total_print_time",
        "total_filament_used",
        "longest_job",
        "longest_print",
    )
    return {field: safe_number(totals.get(field), 0) for field in fields}


async def tool_sensors_list(client, arguments):
    _no_args(arguments)
    data = await client.get_result(
        "/machine/sensors/list",
        not_found_message=(
            "Moonraker sensors component is not available on this printer"
        ),
    )
    sensors = data.get("sensors") if isinstance(data, dict) else None
    if not isinstance(sensors, dict) or len(sensors) > 100:
        raise MoonrakerError("Unexpected sensors response")
    result = []
    for name, info in sorted(sensors.items()):
        info = info if isinstance(info, dict) else {}
        result.append(
            {
                "name": safe_text(name, 120),
                "type": safe_text(info.get("type"), 64),
                "friendly_name": safe_text(info.get("friendly_name"), 120),
            }
        )
    return {"count": len(result), "sensors": result}


def _sensor_argument(arguments):
    args = _only_args(arguments, ("sensor",), ("sensor",))
    sensor = args["sensor"]
    if not isinstance(sensor, str) or not SENSOR_NAME.match(sensor):
        raise MoonrakerError("Invalid sensor name")
    return sensor


async def tool_sensors_info(client, arguments):
    sensor = _sensor_argument(arguments)
    data = await client.get_result(
        "/machine/sensors/info", {"sensor": sensor},
        not_found_message=(
            "Moonraker sensors component is not available on this printer"
        ),
    )
    if not isinstance(data, dict):
        raise MoonrakerError("Unexpected sensor info response")
    return {
        "name": safe_text(data.get("name"), 120) or sensor,
        "type": safe_text(data.get("type"), 64),
        "friendly_name": safe_text(data.get("friendly_name"), 120),
        "values": _sanitize_value(data.get("values")),
    }


async def tool_sensors_measurements(client, arguments):
    sensor = _sensor_argument(arguments)
    data = await client.get_result(
        "/machine/sensors/measurements", {"sensor": sensor},
        max_bytes=256 * 1024,
        not_found_message=(
            "Moonraker sensors component is not available on this printer"
        ),
    )
    if not isinstance(data, dict):
        raise MoonrakerError("Unexpected sensor measurements response")
    result = {}
    for name, series in list(data.items())[:32]:
        if isinstance(series, dict):
            result[safe_text(name, 120) or "sensor"] = {
                field: _sanitize_value(values)
                for field, values in list(series.items())[:16]
                if isinstance(field, str)
            }
    return {"measurements": result}


def _clean_spool(spool):
    if not isinstance(spool, dict):
        raise MoonrakerError("Invalid Spoolman spool record")
    spool_id = spool.get("id")
    if isinstance(spool_id, bool) or not isinstance(spool_id, int) or spool_id < 0:
        raise MoonrakerError("Invalid Spoolman spool identifier")
    filament = spool.get("filament") if isinstance(spool.get("filament"), dict) else {}
    vendor = filament.get("vendor") if isinstance(filament.get("vendor"), dict) else {}

    def weight(value):
        number = safe_number(value, 0)
        return round(number, 2) if number is not None else None

    return {
        "id": spool_id,
        "archived": spool.get("archived") is True,
        "filament": {
            "name": safe_text(filament.get("name"), 100),
            "material": safe_text(filament.get("material"), 100),
            "vendor": safe_text(vendor.get("name"), 100),
            "color_hex": safe_text(filament.get("color_hex"), 100),
        },
        "remaining_weight_g": weight(spool.get("remaining_weight")),
        "used_weight_g": weight(spool.get("used_weight")),
        "initial_weight_g": weight(spool.get("initial_weight")),
    }


async def tool_spoolman_status(client, arguments):
    _no_args(arguments)
    data = await client.get_result("/server/spoolman/status")
    if not isinstance(data, dict):
        raise MoonrakerError("Unexpected Spoolman status response")
    spool_id = data.get("spool_id")
    return {
        "spoolman_connected": data.get("spoolman_connected")
        if isinstance(data.get("spoolman_connected"), bool)
        else None,
        "pending_reports": bool(data.get("pending_reports")),
        "spool_id": spool_id
        if isinstance(spool_id, int) and not isinstance(spool_id, bool) and spool_id >= 0
        else None,
    }


async def tool_spoolman_get_spool(client, arguments):
    args = _only_args(arguments, ("spool_id",), ("spool_id",))
    spool_id = _bounded_int(args.get("spool_id"), "spool_id", 0, 10**9, None)
    if spool_id is None:
        raise MoonrakerError("Invalid spool_id")
    spool = await client.spoolman_get(f"/v1/spool/{spool_id}")
    return _clean_spool(spool)


async def tool_spoolman_inventory(client, arguments):
    _no_args(arguments)
    spools = await client.spoolman_get("/v1/spool")
    if not isinstance(spools, list):
        raise MoonrakerError("Spoolman inventory is not a list")
    if len(spools) > 100:
        raise MoonrakerError("Spoolman inventory exceeds 100 spools")
    inventory = [_clean_spool(spool) for spool in spools]
    return {"count": len(inventory), "spools": inventory}


async def tool_power_status(client, arguments):
    _no_args(arguments)
    data = await client.get_result(
        "/machine/device_power/devices",
        not_found_message=(
            "Moonraker power component is not available on this printer"
        ),
    )
    devices = data.get("devices") if isinstance(data, dict) else None
    if not isinstance(devices, list) or len(devices) > 100:
        raise MoonrakerError("Unexpected power devices response")
    result = []
    for device in devices:
        if not isinstance(device, dict):
            raise MoonrakerError("Unexpected power device entry")
        status = device.get("status")
        result.append(
            {
                "device": safe_text(device.get("device"), 120),
                "status": status if status in ("on", "off", "init", "error") else "unknown",
                "type": safe_text(device.get("type"), 64),
            }
        )
    return {"devices": result}


# --- Snapmaker U1 status (ported from the add-on snapshot module) ------

_SNAPSHOT_OBJECTS = (
    "print_stats",
    "virtual_sdcard",
    "display_status",
    "toolhead",
    "filament_detect",
    "filament_motion_sensor e0_filament",
    "filament_motion_sensor e1_filament",
    "filament_motion_sensor e2_filament",
    "filament_motion_sensor e3_filament",
)


async def _read_snapshot_status(client):
    path = "/printer/objects/query?" + "&".join(
        urllib.parse.quote(name, safe="") for name in _SNAPSHOT_OBJECTS
    )
    data = await client.get_result(path)
    status = data.get("status") if isinstance(data, dict) else None
    if not isinstance(status, dict):
        raise MoonrakerError("Missing Moonraker status payload")
    return status


def _progress(value):
    number = safe_number(value, 0, 1)
    return round(number * 100, 1) if number is not None else None


def normalize_print_status(status):
    if not isinstance(status, dict):
        raise MoonrakerError("Invalid Klipper status")
    stats = status.get("print_stats")
    sdcard = status.get("virtual_sdcard")
    display = status.get("display_status")
    head = status.get("toolhead")
    if not all(isinstance(obj, dict) for obj in (stats, sdcard, display, head)):
        raise MoonrakerError("Missing print status objects")
    state = stats.get("state")
    state = state if state in PRINT_STATES else "unknown"
    info = stats.get("info") if isinstance(stats.get("info"), dict) else {}
    active_tool = head.get("extruder")
    if active_tool not in ("extruder", "extruder1", "extruder2", "extruder3"):
        active_tool = None
    tool_index = {"extruder": 0, "extruder1": 1, "extruder2": 2, "extruder3": 3}.get(
        active_tool
    )
    sensor = (
        status.get(f"filament_motion_sensor e{tool_index}_filament")
        if tool_index is not None
        else None
    )
    sensor = sensor if isinstance(sensor, dict) else {}
    enabled = sensor.get("enabled")
    detected = sensor.get("filament_detected")
    missing = enabled is True and detected is False
    possible_runout = state == "paused" and missing
    return {
        "state": state,
        "filament_alert": {
            "possible_runout": possible_runout,
            "active_tool_sensor_enabled": enabled if isinstance(enabled, bool) else None,
            "active_tool_filament_detected": detected
            if isinstance(detected, bool)
            else None,
            "assessment": (
                "possible_filament_runout"
                if possible_runout
                else "no_filament_detected"
                if missing
                else "no_confirmed_runout"
            ),
            "cause_confirmed": False,
            "note": (
                "A paused print plus an active-tool sensor reporting no "
                "filament suggests runout; this does not prove why Klipper paused."
            ),
        },
        "filename": safe_text(stats.get("filename")),
        "active_tool": {
            "extruder": "T0",
            "extruder1": "T1",
            "extruder2": "T2",
            "extruder3": "T3",
        }.get(active_tool),
        "print_duration_s": safe_number(stats.get("print_duration"), 0),
        "total_duration_s": safe_number(stats.get("total_duration"), 0),
        "filament_used_raw": safe_number(stats.get("filament_used"), 0),
        "current_layer": safe_number(info.get("current_layer"), 0, 100000),
        "total_layers": safe_number(info.get("total_layer"), 0, 100000),
        "display_progress_pct": _progress(display.get("progress")),
        "file_progress_pct": _progress(sdcard.get("progress")),
        "file_active": sdcard.get("is_active") is True,
        "eta_seconds": None,
        "eta_note": "ETA unavailable without a reliable slicer estimate; display/file progress may differ",
    }


def normalize_filament_slots(status):
    if not isinstance(status, dict):
        raise MoonrakerError("Invalid Klipper status")
    detect = status.get("filament_detect")
    if not isinstance(detect, dict) or not isinstance(detect.get("info"), list):
        return {"available": False, "slots": [], "reason": "filament_detect unavailable"}
    info = detect["info"]
    states = detect.get("state")
    if len(info) != 4 or not all(isinstance(item, dict) for item in info):
        raise MoonrakerError("Invalid four-slot filament data")
    slots = []
    for index, item in enumerate(info):
        raw_state = (
            states[index]
            if isinstance(states, list)
            and len(states) == 4
            and isinstance(states[index], int)
            and not isinstance(states[index], bool)
            else None
        )
        motion = status.get(f"filament_motion_sensor e{index}_filament")
        motion = motion if isinstance(motion, dict) else {}
        color = item.get("ARGB_COLOR")
        slots.append(
            {
                "slot": f"T{index}",
                "filament_detected": motion.get("filament_detected")
                if isinstance(motion.get("filament_detected"), bool)
                else None,
                "filament_sensor_enabled": motion.get("enabled")
                if isinstance(motion.get("enabled"), bool)
                else None,
                "material": safe_text(item.get("MAIN_TYPE"), 50),
                "subtype": safe_text(item.get("SUB_TYPE"), 50),
                "manufacturer": safe_text(item.get("MANUFACTURER"), 80),
                "color_hex": f"{color & 0xFFFFFF:06X}"
                if isinstance(color, int)
                and not isinstance(color, bool)
                and 0 <= color <= 0xFFFFFFFF
                else None,
                "detection_state_raw": raw_state,
                "spoolman_id": None,
            }
        )
    return {
        "available": True,
        "slots": slots,
        "spoolman_mapping_note": (
            "Moonraker's single active Spoolman spool ID is not a verified "
            "mapping of the four physical T0-T3 slots"
        ),
    }


async def tool_print_snapshot(client, arguments):
    _no_args(arguments)
    return normalize_print_status(await _read_snapshot_status(client))


async def tool_filament_slots(client, arguments):
    _no_args(arguments)
    return normalize_filament_slots(await _read_snapshot_status(client))


# --- Tool registry -------------------------------------------------------


def _schema(properties=None, required=()):
    return {
        "type": "object",
        "properties": properties or {},
        "required": list(required),
        "additionalProperties": False,
    }


def _definition(name, description, schema, handler, annotations=None,
                needs_context=False):
    return {
        "name": name,
        "description": description,
        "inputSchema": schema,
        "annotations": annotations
        or {"readOnlyHint": True, "destructiveHint": False},
        "handler": handler,
        "needs_context": needs_context,
    }


_WRITE_ANNOTATIONS = {"readOnlyHint": False, "destructiveHint": True}
_OPERATION_ID = {"operation_id": {"type": "string", "format": "uuid"}}
_UUID_NOTE = (
    " Supply a fresh UUID4 operation_id for each newly approved action; "
    "reuse the same ID only to recover its result, never to repeat the "
    "physical command."
)


_FILENAME = {"filename": {"type": "string"}}

TOOLS = {
    tool["name"]: tool
    for tool in (
        _definition(
            "moonraker_mcp_version",
            "Report the Moonraker MCP integration version and, when reachable, the Moonraker version. Read-only.",
            _schema(),
            tool_mcp_version,
            needs_context=True,
        ),
        _definition(
            "moonraker_server_info",
            "Read a minimal Moonraker health snapshot (versions and Klippy state). Read-only.",
            _schema(),
            tool_server_info,
        ),
        _definition(
            "moonraker_printer_info",
            "Read the printer state and Klipper software version. Read-only.",
            _schema(),
            tool_printer_info,
        ),
        _definition(
            "moonraker_temperature_store",
            "Read recent heater temperature, target and power series. Read-only.",
            _schema(),
            tool_temperature_store,
        ),
        _definition(
            "moonraker_connection_status",
            "Check whether Moonraker is reachable and Klippy is ready. Use before printer queries; an unreachable printer may be switched off or disconnected. Read-only; never powers on the printer.",
            _schema(),
            tool_connection_status,
        ),
        _definition(
            "moonraker_jobqueue_status",
            "Read the Moonraker job queue state and queued jobs (opt-in profile). Read-only.",
            _schema(),
            tool_jobqueue_status,
        ),
        _definition(
            "moonraker_files_list",
            "List G-code files on Moonraker (read only, opt-in).",
            _schema(),
            tool_files_list,
        ),
        _definition(
            "moonraker_files_metadata",
            "Get metadata of one G-code file (read only, opt-in).",
            _schema(_FILENAME, ("filename",)),
            tool_files_metadata,
        ),
        _definition(
            "moonraker_files_preview",
            "Read up to 16 KiB from the start of a G-code file (read only, opt-in).",
            _schema(_FILENAME, ("filename",)),
            tool_files_preview,
        ),
        _definition(
            "moonraker_objects_list",
            "List available Klipper objects (opt-in profile). Read-only.",
            _schema(),
            tool_objects_list,
        ),
        _definition(
            "moonraker_objects_query",
            "Query up to 20 named Klipper objects; values are privacy-filtered (opt-in profile). Read-only.",
            _schema(
                {"objects": {"type": "array", "items": {"type": "string"}, "maxItems": 20}},
                ("objects",),
            ),
            tool_objects_query,
        ),
        _definition(
            "moonraker_history_list",
            "List recent print jobs from Moonraker history (opt-in profile). Read-only.",
            _schema(
                {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                    "start": {"type": "integer", "minimum": 0},
                }
            ),
            tool_history_list,
        ),
        _definition(
            "moonraker_history_job",
            "Read one print job from Moonraker history by uid (opt-in profile). Read-only.",
            _schema({"uid": {"type": "string"}}, ("uid",)),
            tool_history_job,
        ),
        _definition(
            "moonraker_history_totals",
            "Read Moonraker history totals (opt-in profile). Read-only.",
            _schema(),
            tool_history_totals,
        ),
        _definition(
            "moonraker_sensors_list",
            "List additional Moonraker sensors (opt-in profile). Read-only.",
            _schema(),
            tool_sensors_list,
        ),
        _definition(
            "moonraker_sensors_info",
            "Read information for one additional Moonraker sensor (opt-in profile). Read-only.",
            _schema({"sensor": {"type": "string"}}, ("sensor",)),
            tool_sensors_info,
        ),
        _definition(
            "moonraker_sensors_measurements",
            "Read measurements for one additional Moonraker sensor (opt-in profile). Read-only.",
            _schema({"sensor": {"type": "string"}}, ("sensor",)),
            tool_sensors_measurements,
        ),
        _definition(
            "moonraker_spoolman_status",
            "Read Spoolman connection status and active spool id through Moonraker (opt-in profile). Read-only.",
            _schema(),
            tool_spoolman_status,
        ),
        _definition(
            "moonraker_spoolman_get_spool",
            "Read one Spoolman spool by id through Moonraker's read-only proxy (opt-in profile).",
            _schema(
                {"spool_id": {"type": "integer", "minimum": 0}}, ("spool_id",)
            ),
            tool_spoolman_get_spool,
        ),
        _definition(
            "moonraker_spoolman_inventory",
            "List up to 100 Spoolman inventory spools through Moonraker's read-only proxy. Includes material, vendor, color and remaining weight. Only available when Spoolman profile is enabled.",
            _schema(),
            tool_spoolman_inventory,
        ),
        _definition(
            "moonraker_power_status",
            "Read the state of Moonraker-managed power devices (opt-in profile). Read-only; never switches power.",
            _schema(),
            tool_power_status,
        ),
        _definition(
            "moonraker_print_snapshot",
            "Read filtered live print state, layers, active tool, duration and two distinct progress measures; no speculative ETA. Read-only.",
            _schema(),
            tool_print_snapshot,
        ),
        _definition(
            "moonraker_filament_slots",
            "Read filtered filament material and color for T0-T3 without revealing NFC identifiers. Does not assert Spoolman mapping. Read-only.",
            _schema(),
            tool_filament_slots,
        ),
        # --- Safe Print write tools (phase B, opt-in per permission) ---
        _definition(
            "moonraker_safe_print_start",
            "START A PRINT JOB (physical movement/heating). Changes printer state. Ask the user explicitly before calling. Requires a validated G-code filename, CONFIRM_START and a separately enabled permission; only when idle, after preflight of file metadata and filament sensors." + _UUID_NOTE,
            _schema(
                {
                    "confirmation": {"type": "string", "enum": ["CONFIRM_START"]},
                    "filename": {"type": "string"},
                    **_OPERATION_ID,
                },
                ("confirmation", "filename", "operation_id"),
            ),
            tool_safe_print_start,
            annotations=_WRITE_ANNOTATIONS,
            needs_context=True,
        ),
        _definition(
            "moonraker_safe_print_pause",
            "PAUSE PRINT. Changes printer state. Requires explicit user approval, a separately enabled permission and confirmation CONFIRM_PAUSE; only when Klipper is ready and state is printing." + _UUID_NOTE,
            _schema(
                {
                    "confirmation": {"type": "string", "enum": ["CONFIRM_PAUSE"]},
                    **_OPERATION_ID,
                },
                ("confirmation", "operation_id"),
            ),
            tool_safe_print_pause,
            annotations=_WRITE_ANNOTATIONS,
            needs_context=True,
        ),
        _definition(
            "moonraker_safe_print_resume",
            "RESUME PRINT. Changes printer state. Requires explicit user approval, a separately enabled permission and confirmation CONFIRM_RESUME; only when Klipper is ready and state is paused. A lost response is reported as unconfirmed and must not be retried automatically." + _UUID_NOTE,
            _schema(
                {
                    "confirmation": {"type": "string", "enum": ["CONFIRM_RESUME"]},
                    **_OPERATION_ID,
                },
                ("confirmation", "operation_id"),
            ),
            tool_safe_print_resume,
            annotations=_WRITE_ANNOTATIONS,
            needs_context=True,
        ),
        _definition(
            "moonraker_safe_print_cancel",
            "CANCEL ACTIVE PRINT (irreversible). Changes printer state. Ask the user explicitly before calling. Requires the exact current G-code filename, CONFIRM_CANCEL and a separately enabled permission; only in printing/paused." + _UUID_NOTE,
            _schema(
                {
                    "confirmation": {"type": "string", "enum": ["CONFIRM_CANCEL"]},
                    "expected_filename": {"type": "string"},
                    **_OPERATION_ID,
                },
                ("confirmation", "expected_filename", "operation_id"),
            ),
            tool_safe_print_cancel,
            annotations=_WRITE_ANNOTATIONS,
            needs_context=True,
        ),
        _definition(
            "moonraker_safe_print_operation_status",
            "Read a stored Safe Print operation by UUID4 and separately observe current printer state. Never sends physical commands, never changes the original result, and current state does not establish causality.",
            _schema(dict(_OPERATION_ID), ("operation_id",)),
            tool_safe_print_operation_status,
            needs_context=True,
        ),
        _definition(
            "moonraker_safe_gcode_stage_chunk",
            "Stage one bounded G-code chunk locally (base64, max 8 KiB decoded, strictly sequential by offset). Never uploads or starts a print. Requires explicit CONFIRM_STAGE and the upload permission. The final chunk must complete the declared SHA-256.",
            _schema(
                {
                    "filename": {"type": "string"},
                    "sha256": {"type": "string"},
                    "offset": {"type": "integer", "minimum": 0},
                    "chunk_b64": {"type": "string"},
                    "final": {"type": "boolean"},
                    "confirmation": {"type": "string", "enum": ["CONFIRM_STAGE"]},
                },
                ("filename", "sha256", "offset", "chunk_b64", "final", "confirmation"),
            ),
            tool_safe_gcode_stage_chunk,
            annotations={"readOnlyHint": False, "destructiveHint": False},
            needs_context=True,
        ),
        _definition(
            "moonraker_safe_gcode_abort_stage",
            "Abort one incomplete staged G-code transfer only. Never deletes completed files or contacts a printer. Requires CONFIRM_ABORT_STAGE and the upload permission.",
            _schema(
                {
                    "filename": {"type": "string"},
                    "sha256": {"type": "string"},
                    "confirmation": {
                        "type": "string",
                        "enum": ["CONFIRM_ABORT_STAGE"],
                    },
                },
                ("filename", "sha256", "confirmation"),
            ),
            tool_safe_gcode_abort_stage,
            annotations=_WRITE_ANNOTATIONS,
            needs_context=True,
        ),
        _definition(
            "moonraker_safe_gcode_upload",
            "Upload a pre-staged, SHA-256-verified G-code to Moonraker with print=false, only after explicit approval (CONFIRM_UPLOAD) and with the upload permission enabled. NEVER starts a print.",
            _schema(
                {
                    "filename": {"type": "string"},
                    "sha256": {"type": "string"},
                    "confirmation": {"type": "string", "enum": ["CONFIRM_UPLOAD"]},
                },
                ("filename", "sha256", "confirmation"),
            ),
            tool_safe_gcode_upload,
            annotations={"readOnlyHint": False, "destructiveHint": False},
            needs_context=True,
        ),
    )
}


def public_definitions(allowed):
    """Tool definitions for tools/list, without internal handlers."""
    return [
        {
            key: value
            for key, value in TOOLS[name].items()
            if key not in ("handler", "needs_context")
        }
        for name in sorted(allowed)
        if name in TOOLS
    ]
