"""Fail-closed, read-only tool policy for Moonraker MCP (phase A).

The policy is enforced both when listing tools and when calling them.
Safe Print write tools do not exist in this phase; unknown profiles and
unknown tools are always denied.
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


class PolicyError(ValueError):
    """Raised when a tool or profile is not permitted."""


def allowed_tools(profiles):
    """Return the allowed tool set for explicitly enabled profiles.

    Unknown profiles fail closed instead of being ignored.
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
    return frozenset(allowed)


def authorize_call(name, allowed):
    """Enforce the policy again on tools/call."""
    if not isinstance(name, str) or name not in allowed:
        raise PolicyError("Tool is not permitted by read-only policy")
    return True
