"""Stateless MCP Streamable HTTP JSON-RPC handling (read-only phase A).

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

    VERSION = "0.1.0-beta.1"

SUPPORTED_PROTOCOL_VERSIONS = ("2025-03-26", "2025-06-18")
# A newer client may propose 2025-11-25 during initialize; negotiate back
# to the newest version this implementation actually supports.
CLIENT_PROTOCOL_VERSIONS = SUPPORTED_PROTOCOL_VERSIONS + ("2025-11-25",)
DEFAULT_PROTOCOL_VERSION = "2025-06-18"

MAX_ARGUMENT_BYTES = 16 * 1024


def _error(request_id, code, message):
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": message},
    }


def _result(request_id, result):
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


async def handle_message(client, allowed, message):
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
                    "Read-only Moonraker printer information. This phase "
                    "cannot start, pause, resume or cancel prints, upload "
                    "files, run G-code or switch power."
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
            return _tool_error(request_id, "Tool is not permitted by read-only policy")
        tool = TOOLS.get(name)
        if tool is None:
            return _tool_error(request_id, "Unknown tool")
        try:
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
