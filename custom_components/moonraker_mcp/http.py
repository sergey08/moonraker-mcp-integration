"""Authenticated MCP endpoint on the Home Assistant HTTP listener."""

import json
from hmac import compare_digest

from aiohttp import web
from homeassistant.components.http import HomeAssistantView
from homeassistant.core import HomeAssistant

from .const import DOMAIN
from .protocol import handle_message

MAX_BODY = 1024 * 1024


class MCPView(HomeAssistantView):
    """Expose the MCP server with its own Bearer token."""

    url = "/api/moonraker_mcp/mcp"
    name = "api:moonraker_mcp:mcp"
    requires_auth = False

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass

    async def post(self, request: web.Request) -> web.Response:
        runtime = self.hass.data.get(DOMAIN)
        if runtime is None:
            raise web.HTTPNotFound()
        # Browser-originated requests are never required by MCP clients.
        if "Origin" in request.headers:
            raise web.HTTPForbidden()
        scheme, _, token = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not compare_digest(
            token.encode(), runtime.token.encode()
        ):
            raise web.HTTPUnauthorized(
                headers={"WWW-Authenticate": 'Bearer realm="Moonraker MCP"'}
            )
        payload = bytearray()
        async for chunk in request.content.iter_chunked(65536):
            payload.extend(chunk)
            if len(payload) > MAX_BODY:
                raise web.HTTPRequestEntityTooLarge(
                    max_size=MAX_BODY, actual_size=len(payload)
                )
        try:
            message = json.loads(payload)
        except (ValueError, UnicodeError):
            return web.json_response(
                {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                },
                status=400,
                headers={"Cache-Control": "no-store"},
            )
        response = await handle_message(
            runtime.client, runtime.allowed, message, runtime.context
        )
        if response is None:
            return web.Response(status=202, headers={"Cache-Control": "no-store"})
        return web.json_response(response, headers={"Cache-Control": "no-store"})

    async def get(self, request: web.Request) -> web.Response:
        # Stateless server: no server-initiated SSE stream is offered.
        raise web.HTTPMethodNotAllowed("GET", ["POST"])

    delete = get
