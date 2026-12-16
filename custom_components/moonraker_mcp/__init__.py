"""Home Assistant integration for the Moonraker MCP server."""

import asyncio
from dataclasses import dataclass
from pathlib import Path

from aiohttp import ClientError, ClientTimeout
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_validation import config_entry_only_config_schema

from .client import (
    MoonrakerClient,
    MoonrakerError,
    MoonrakerTimeoutError,
    read_response_body,
)
from .const import (
    CONF_ENABLE_TUNNEL,
    CONF_MCP_TOKEN,
    CONF_MOONRAKER_API_KEY,
    CONF_MOONRAKER_URL,
    CONF_PROFILES,
    CONF_TUNNEL_ID,
    DOMAIN,
)
from .http import MCPView
from .protocol import handle_message
from .tunnel import TunnelError, TunnelManager, TunnelPaths
from .policy import allowed_tools, resolve_profiles, resolve_write_permissions, write_tools_for
from .safe_print import (
    OperationJournal,
    SafePrintContext,
    cleanup_stale_parts,
    ensure_private_dir,
)

MAX_RESPONSE_BYTES = 1024 * 1024

CONFIG_SCHEMA = config_entry_only_config_schema(DOMAIN)


@dataclass
class Runtime:
    """Per-entry runtime: client, Bearer token, policy and Safe Print."""

    client: MoonrakerClient
    token: str
    allowed: frozenset
    context: SafePrintContext
    tunnel: TunnelManager | None = None


def _make_transport(hass: HomeAssistant):
    session = async_get_clientsession(hass)

    async def transport(method, url, headers, body):
        # RESUME acknowledgements can be slow on the U1 (known from the
        # add-on validation) and G-code uploads move real bytes; give
        # those bounded longer windows. A timeout on a write is an
        # unknown outcome, never an automatic retry.
        total = 15
        if url.endswith("/printer/print/resume"):
            total = 25
        elif body is not None and len(body) > 1024 * 1024:
            total = 120
        try:
            async with session.request(
                method,
                url,
                headers=headers,
                data=body,
                allow_redirects=False,
                timeout=ClientTimeout(total=total, connect=5),
            ) as response:
                raw = await read_response_body(
                    response.content, MAX_RESPONSE_BYTES
                )
                return response.status, raw
        except asyncio.TimeoutError as exc:
            raise MoonrakerTimeoutError(
                "Moonraker did not answer in time"
            ) from exc
        except ClientError as exc:
            raise MoonrakerError("Moonraker is unreachable") from exc

    return transport


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the MCP endpoint once, independently of entry reloads."""
    hass.http.register_view(MCPView(hass))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Create the client and Safe Print context from entry and options.

    Write permissions default to off; entries created before phase B
    have no write keys and stay read-only. The journal and staging live
    in the private ``.storage/moonraker_mcp/`` directory.
    """
    data = {**entry.data, **entry.options}
    client = MoonrakerClient(
        _make_transport(hass),
        data[CONF_MOONRAKER_URL],
        data.get(CONF_MOONRAKER_API_KEY, ""),
    )
    write_permissions = resolve_write_permissions(data)
    allowed = allowed_tools(resolve_profiles(data), write_permissions)
    write_enabled = bool(write_tools_for(write_permissions))
    storage_dir = Path(hass.config.path(".storage", DOMAIN))
    staging_dir = storage_dir / "staging"

    async def run_sync(func, *args):
        return await hass.async_add_executor_job(func, *args)

    context = SafePrintContext(
        client=client,
        journal=OperationJournal(storage_dir / "operations.sqlite3"),
        staging_dir=staging_dir,
        write_enabled=write_enabled,
        run_sync=run_sync,
    )
    if write_enabled:
        # Prepare private storage and drop stale partial uploads before
        # accepting any write call.
        await run_sync(ensure_private_dir, staging_dir)
        await run_sync(cleanup_stale_parts, 7 * 24 * 60 * 60, staging_dir)
    runtime = Runtime(
        client=client,
        token=data[CONF_MCP_TOKEN],
        allowed=allowed,
        context=context,
    )
    entry.runtime_data = runtime
    hass.data[DOMAIN] = runtime
    if data.get(CONF_ENABLE_TUNNEL):
        # Optional ChatGPT tunnel; fail-closed preflight, never blocks
        # the integration itself if the binary/key are not in place.
        paths = TunnelPaths(storage_dir / "tunnel")

        async def tunnel_handler(token, message):
            from hmac import compare_digest

            if not compare_digest(token.encode(), runtime.token.encode()):
                return {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32001, "message": "Unauthorized"},
                }
            return await handle_message(
                runtime.client, runtime.allowed, message, runtime.context
            )

        manager = TunnelManager(
            paths,
            data.get(CONF_TUNNEL_ID, ""),
            runtime.token,
            tunnel_handler,
        )
        runtime.tunnel = manager
        try:
            await manager.start()
        except TunnelError:
            import logging

            logging.getLogger(__name__).warning(
                "Moonraker MCP tunnel not started: preflight failed "
                "(check tunnel id, binary and stored key)"
            )
            manager.state = "preflight_failed"
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def _async_reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Remove MCP access for this entry and stop the tunnel."""
    runtime = getattr(entry, "runtime_data", None)
    if runtime is not None and runtime.tunnel is not None:
        await runtime.tunnel.stop()
    if hass.data.get(DOMAIN) is entry.runtime_data:
        hass.data.pop(DOMAIN, None)
    return True
