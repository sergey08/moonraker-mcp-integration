"""Stateless MCP Streamable HTTP JSON-RPC handling.

Implemented directly instead of running a second local server process:
the Home Assistant view authenticates the Bearer token and hands the
decoded message here. Responses are plain JSON, which Streamable HTTP
servers may return instead of an SSE stream.
"""

import json

try:
    from .client import MoonrakerError
    from .const import VERSION
    from .policy import PolicyError, authorize_call
    from .tools import TOOLS, public_definitions
except ImportError:  # Offline tests
    from client import MoonrakerError
    from policy import PolicyError, authorize_call
    from tools import TOOLS, public_definitions

    VERSION = "0.3.0-beta.3"

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2025-06-18")
# A newer client may propose 2025-11-25 during initialize; negotiate back
# to the newest version this implementation actually supports.
CLIENT_PROTOCOL_VERSIONS = SUPPORTED_PROTOCOL_VERSIONS + ("2025-11-25",)
DEFAULT_PROTOCOL_VERSION = "2025-06-18"

# 16 KiB covers every read tool; Safe Print stage chunks carry up to
# 8 KiB decoded (~11 KiB base64) plus envelope, still well bounded.
MAX_ARGUMENT_BYTES = 16 * 1024


def _error(request_id, code, message):
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _result(request_id, result):
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


async def handle_message(client, allowed, message, context=None):
    """Handle one JSON-RPC message; return a response dict or None."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return _error(None, -32600, "Invalid Request")
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") or {}
    if not isinstance(method, str) or not isinstance(params, dict):
        return _error(request_id, -32600, "Invalid Request")

    if method.startswith("notifications/"):
        return None

    if method == "initialize":
        proposed = params.get("protocolVersion")
        negotiated = (
            proposed
            if proposed in SUPPORTED_PROTOCOL_VERSIONS
            else DEFAULT_PROTOCOL_VERSION
            if proposed in CLIENT_PROTOCOL_VERSIONS or proposed is None
            else DEFAULT_PROTOCOL_VERSION
        )
        return _result(
            request_id,
            {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "Moonraker MCP", "version": VERSION},
                "instructions": (
                    "Moonraker printer access. Read-only tools are always "
                    "available per enabled profiles. Safe Print write tools "
                    "only appear when the user enabled the master switch and "
                    "the individual permission in Home Assistant; they change "
                    "printer state, so obtain explicit user approval before "
                    "calling them and never retry a physical command "
                    "automatically. There is no arbitrary G-code execution "
                    "or power switching."
                ),
            },
        )

    if method == "ping":
        return _result(request_id, {})

    if method == "tools/list":
        return _result(request_id, {"tools": public_definitions(allowed)})

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(arguments, dict):
            return _error(request_id, -32602, "Invalid tool arguments")
        if len(json.dumps(arguments).encode("utf-8")) > MAX_ARGUMENT_BYTES:
            return _error(request_id, -32602, "Tool arguments too large")
        try:
            authorize_call(name, allowed)
        except PolicyError:
            return _tool_error(request_id, "Tool is not permitted by policy")
        tool = TOOLS.get(name)
        if tool is None:
            return _tool_error(request_id, "Unknown tool")
        try:
            if tool.get("needs_context"):
                output = await tool["handler"](client, arguments, context)
            else:
                output = await tool["handler"](client, arguments)
        except MoonrakerError as exc:
            return _tool_error(request_id, str(exc))
        except Exception:  # Never leak internals, URLs or secrets.
            return _tool_error(request_id, "Moonraker request failed")
        return _result(
            request_id,
            {
                "content": [
                    {"type": "text", "text": json.dumps(output, ensure_ascii=False)}
                ],
                "structuredContent": output,
                "isError": False,
            },
        )

    return _error(request_id, -32601, "Method not found")


def _tool_error(request_id, message):
    return _result(
        request_id,
        {
            "content": [{"type": "text", "text": message}],
            "isError": True,
        },
    )
