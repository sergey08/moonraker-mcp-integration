"""Home Assistant integration for the read-only Moonraker MCP server."""

import asyncio
from dataclasses import dataclass

from aiohttp import ClientError, ClientTimeout
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.config_validation import config_entry_only_config_schema

from .client import MoonrakerClient, MoonrakerError, read_response_body
from .const import (
    CONF_MCP_TOKEN,
    CONF_MOONRAKER_API_KEY,
    CONF_MOONRAKER_URL,
    CONF_PROFILES,
    DOMAIN,
)
from .http import MCPView
from .policy import allowed_tools

MAX_RESPONSE_BYTES = 1024 * 1024

CONFIG_SCHEMA = config_entry_only_config_schema(DOMAIN)


@dataclass
class Runtime:
    """Per-entry runtime: client, Bearer token and allowed tools."""

    client: MoonrakerClient
    token: str
    allowed: frozenset


def _make_transport(hass: HomeAssistant):
    session = async_get_clientsession(hass)

    async def transport(method, url, headers, body):
        try:
            async with session.request(
                method,
                url,
                headers=headers,
                data=body,
                allow_redirects=False,
                timeout=ClientTimeout(total=15, connect=5),
            ) as response:
                raw = await read_response_body(
                    response.content, MAX_RESPONSE_BYTES
                )
                return response.status, raw
        except (ClientError, asyncio.TimeoutError) as exc:
            raise MoonrakerError("Moonraker is unreachable") from exc

    return transport


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register the MCP endpoint once, independently of entry reloads."""
    hass.http.register_view(MCPView(hass))
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Create the read-only client from the config entry and options."""
    data = {**entry.data, **entry.options}
    client = MoonrakerClient(
        _make_transport(hass),
        data[CONF_MOONRAKER_URL],
        data.get(CONF_MOONRAKER_API_KEY, ""),
    )
    runtime = Runtime(
        client=client,
        token=data[CONF_MCP_TOKEN],
        allowed=allowed_tools(data.get(CONF_PROFILES, [])),
    )
    entry.runtime_data = runtime
    hass.data[DOMAIN] = runtime
    entry.async_on_unload(entry.add_update_listener(_async_reload))
    return True


async def _async_reload(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Remove MCP access for this entry."""
    if hass.data.get(DOMAIN) is entry.runtime_data:
        hass.data.pop(DOMAIN, None)
    return True
