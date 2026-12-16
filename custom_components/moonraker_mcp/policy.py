"""Fail-closed tool policy for Moonraker MCP.

Enforced both when listing tools and when calling them. Read-only
profiles are opt-in; Safe Print write tools additionally require the
master switch (``enable_write_actions``) plus their individual
permission, all defaulting to off. Unknown profiles, unknown
permissions and non-boolean permission values always fail closed.
"""

BASE_TOOLS = frozenset(
    (
        "moonraker_mcp_version",
        "moonraker_server_info",
        "moonraker_printer_info",
        "moonraker_temperature_store",
        "moonraker_connection_status",
    )
)

OPTIONAL_PROFILES = {
    "jobqueue": frozenset(("moonraker_jobqueue_status",)),
    "files": frozenset(
        (
            "moonraker_files_list",
            "moonraker_files_metadata",
            "moonraker_files_preview",
        )
    ),
    "objects": frozenset(
        ("moonraker_objects_list", "moonraker_objects_query")
    ),
    "history": frozenset(
        (
            "moonraker_history_list",
            "moonraker_history_job",
            "moonraker_history_totals",
        )
    ),
    "sensors": frozenset(
        (
            "moonraker_sensors_info",
            "moonraker_sensors_list",
            "moonraker_sensors_measurements",
        )
    ),
    "spoolman": frozenset(
        (
            "moonraker_spoolman_status",
            "moonraker_spoolman_get_spool",
            "moonraker_spoolman_inventory",
        )
    ),
    "power": frozenset(("moonraker_power_status",)),
    "u1_status": frozenset(
        ("moonraker_print_snapshot", "moonraker_filament_slots")
    ),
}

PROFILE_NAMES = tuple(OPTIONAL_PROFILES)

# Safe Print write permissions. Keys match the config/options entries.
WRITE_MASTER = "enable_write_actions"
WRITE_PERMISSIONS = {
    "allow_print_start": frozenset(("moonraker_safe_print_start",)),
    "allow_print_pause": frozenset(("moonraker_safe_print_pause",)),
    "allow_print_resume": frozenset(("moonraker_safe_print_resume",)),
    "allow_print_cancel": frozenset(("moonraker_safe_print_cancel",)),
    "allow_gcode_upload": frozenset(
        (
            "moonraker_safe_gcode_upload",
            "moonraker_safe_gcode_stage_chunk",
            "moonraker_safe_gcode_abort_stage",
        )
    ),
}
WRITE_PERMISSION_KEYS = (WRITE_MASTER,) + tuple(WRITE_PERMISSIONS)
PRINT_PERMISSION_KEYS = (
    "allow_print_start",
    "allow_print_pause",
    "allow_print_resume",
    "allow_print_cancel",
)
OPERATION_STATUS_TOOL = "moonraker_safe_print_operation_status"
WRITE_TOOLS = frozenset().union(*WRITE_PERMISSIONS.values()) | {
    OPERATION_STATUS_TOOL
}


WRITE_SELECTION_KEY = "safe_print_permissions"
# One unified checkbox list in the UI: read profiles plus print-control
# permissions. Stored legacy fields keep working (migration on read).
PERMISSIONS_KEY = "permissions"
PERMISSION_KEYS = PROFILE_NAMES + WRITE_PERMISSION_KEYS


def write_permissions_from_selection(selection):
    """Map the checkbox multi-select to permission booleans, fail-closed."""
    if selection is None:
        selection = []
    if not isinstance(selection, (list, tuple)):
        raise PolicyError("Unknown write permission")
    selected = set()
    for key in selection:
        if key not in WRITE_PERMISSION_KEYS:
            raise PolicyError("Unknown write permission")
        selected.add(key)
    return {key: key in selected for key in WRITE_PERMISSION_KEYS}


def selection_from_write_permissions(write_permissions):
    """Checkbox selection for stored permission booleans (migration)."""
    if not write_permissions:
        return []
    return [
        key for key in WRITE_PERMISSION_KEYS if write_permissions.get(key) is True
    ]


def resolve_write_permissions(data):
    """Permissions from entry data/options, new selection or legacy booleans.

    The checkbox selection wins when present; entries saved before it
    keep their boolean switches. Unknown values fail closed via
    :func:`write_tools_for` validation of the boolean mapping.
    """
    if PERMISSIONS_KEY in data:
        return write_permissions_from_selection(
            [k for k in data[PERMISSIONS_KEY] if k in WRITE_PERMISSION_KEYS]
            if isinstance(data[PERMISSIONS_KEY], (list, tuple))
            else data[PERMISSIONS_KEY]
        )
    if WRITE_SELECTION_KEY in data:
        return write_permissions_from_selection(data[WRITE_SELECTION_KEY])
    return {key: data.get(key, False) for key in WRITE_PERMISSION_KEYS}


class PolicyError(ValueError):
    """Raised when a tool or profile is not permitted."""


def write_tools_for(write_permissions):
    """Resolve Safe Print tools from permission switches, fail-closed.

    ``write_permissions`` maps permission keys to booleans. Without the
    master switch no write tool is granted, whatever the individual
    switches say. The operation-status reader follows any print
    permission, mirroring the add-on.
    """
    if write_permissions is None:
        write_permissions = {}
    if not isinstance(write_permissions, dict):
        raise PolicyError("Unknown write permission")
    for key, value in write_permissions.items():
        if key not in WRITE_PERMISSION_KEYS or type(value) is not bool:
            raise PolicyError("Unknown write permission")
    if not write_permissions.get(WRITE_MASTER, False):
        return frozenset()
    allowed = set()
    for key, tools in WRITE_PERMISSIONS.items():
        if write_permissions.get(key, False):
            allowed.update(tools)
    if any(write_permissions.get(key, False) for key in PRINT_PERMISSION_KEYS):
        allowed.add(OPERATION_STATUS_TOOL)
    return frozenset(allowed)


def allowed_tools(profiles, write_permissions=None):
    """Return the allowed tool set for explicitly enabled options.

    Unknown profiles fail closed instead of being ignored. Write tools
    are only added through :func:`write_tools_for`.
    """
    if profiles is None:
        profiles = []
    if not isinstance(profiles, (list, tuple)):
        raise PolicyError("Unknown optional read-only profile")
    allowed = set(BASE_TOOLS)
    for profile in profiles:
        if not isinstance(profile, str) or profile not in OPTIONAL_PROFILES:
            raise PolicyError("Unknown optional read-only profile")
        allowed.update(OPTIONAL_PROFILES[profile])
    allowed.update(write_tools_for(write_permissions))
    return frozenset(allowed)


def authorize_call(name, allowed):
    """Enforce the policy again on tools/call."""
    if not isinstance(name, str) or name not in allowed:
        raise PolicyError("Tool is not permitted by policy")
    return True


def split_permission_selection(selection):
    """Split the unified UI list into (profiles, write permissions)."""
    if selection is None:
        selection = []
    if not isinstance(selection, (list, tuple)):
        raise PolicyError("Unknown permission")
    profiles, write = [], []
    for key in selection:
        if key in OPTIONAL_PROFILES:
            profiles.append(key)
        elif key in WRITE_PERMISSION_KEYS:
            write.append(key)
        else:
            raise PolicyError("Unknown permission")
    return profiles, write_permissions_from_selection(write)


def selection_from_data(data):
    """Unified selection from stored data, migrating legacy fields."""
    if PERMISSIONS_KEY in data:
        profiles, write = split_permission_selection(data[PERMISSIONS_KEY])
    else:
        profiles = [k for k in data.get("profiles", []) if k in OPTIONAL_PROFILES]
        write = resolve_write_permissions(data)
    return profiles + selection_from_write_permissions(write)


def resolve_profiles(data):
    """Read profiles from unified selection or legacy field."""
    if PERMISSIONS_KEY in data:
        return split_permission_selection(data[PERMISSIONS_KEY])[0]
    return list(data.get("profiles", []))
