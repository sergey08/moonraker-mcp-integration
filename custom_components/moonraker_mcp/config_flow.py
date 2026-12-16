"""Config flow for Moonraker MCP."""

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .client import MoonrakerClient, MoonrakerError, validate_base_url
from .const import (
    CONF_ENABLE_TUNNEL,
    CONF_MCP_TOKEN,
    CONF_MOONRAKER_API_KEY,
    CONF_MOONRAKER_URL,
    CONF_PROFILES,
    CONF_SAFE_PRINT_PERMISSIONS,
    CONF_TUNNEL_API_KEY,
    CONF_TUNNEL_ID,
    DEFAULT_MOONRAKER_URL,
    DOMAIN,
    WRITE_PERMISSION_KEYS,
)
from .tunnel import TunnelError, TunnelPaths, validate_runtime_key, validate_tunnel_id
from .policy import (
    PROFILE_NAMES,
    allowed_tools,
    resolve_write_permissions,
    selection_from_write_permissions,
    write_permissions_from_selection,
    write_tools_for,
)

PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
PROFILES_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=list(PROFILE_NAMES),
        multiple=True,
        mode=SelectSelectorMode.LIST,
        translation_key="profiles",
    )
)
MIN_TOKEN_LENGTH = 32
# Same checkbox list rendering as the read-only profiles. Boolean
# selectors render as toggles in HA, so Safe Print permissions are a
# multi-select; stored booleans are migrated on read (see policy.py).
SAFE_PRINT_SELECTOR = SelectSelector(
    SelectSelectorConfig(
        options=list(WRITE_PERMISSION_KEYS),
        multiple=True,
        mode=SelectSelectorMode.LIST,
        translation_key="safe_print_permissions",
    )
)


def _validate(values):
    """Validate form values; return an error key or None."""
    try:
        validate_base_url(values.get(CONF_MOONRAKER_URL, ""))
    except MoonrakerError:
        return "invalid_url"
    if len(values.get(CONF_MCP_TOKEN, "")) < MIN_TOKEN_LENGTH:
        return "token_too_short"
    try:
        allowed_tools(values.get(CONF_PROFILES, []))
    except ValueError:
        return "invalid_profiles"
    try:
        write_tools_for(resolve_write_permissions(values))
    except ValueError:
        return "invalid_write_permissions"
    return None


def _write_schema_fields(current):
    """Safe Print checkbox list, all off unless explicitly enabled."""
    try:
        selection = selection_from_write_permissions(
            resolve_write_permissions(current)
        )
    except ValueError:
        selection = []
    return {
        vol.Optional(
            CONF_SAFE_PRINT_PERMISSIONS, default=selection
        ): SAFE_PRINT_SELECTOR
    }


def _write_values(selection):
    """Selection plus derived booleans, kept for downgrade compatibility."""
    permissions = write_permissions_from_selection(selection)
    return {
        CONF_SAFE_PRINT_PERMISSIONS: selection_from_write_permissions(
            permissions
        ),
        **permissions,
    }


class MoonrakerMCPConfigFlow(ConfigFlow, domain=DOMAIN):
    """Configure a single Moonraker MCP instance."""

    VERSION = 1

    async def async_step_user(self, user_input=None):
        if self._async_current_entries():
            return self.async_abort(reason="single_instance_allowed")
        errors = {}
        if user_input is not None:
            values = {
                CONF_MOONRAKER_URL: user_input[CONF_MOONRAKER_URL].strip(),
                CONF_MOONRAKER_API_KEY: user_input.get(
                    CONF_MOONRAKER_API_KEY, ""
                ).strip(),
                CONF_MCP_TOKEN: user_input[CONF_MCP_TOKEN].strip(),
                CONF_PROFILES: user_input.get(CONF_PROFILES, []),
                **_write_values(
                    user_input.get(CONF_SAFE_PRINT_PERMISSIONS, [])
                ),
            }
            error = _validate(values)
            if error is None:
                error = await self._async_check_connection(values)
            if error is None:
                return self.async_create_entry(title="Moonraker MCP", data=values)
            errors["base"] = error
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_MOONRAKER_URL, default=DEFAULT_MOONRAKER_URL
                    ): str,
                    vol.Optional(CONF_MOONRAKER_API_KEY, default=""): PASSWORD,
                    vol.Required(CONF_MCP_TOKEN): PASSWORD,
                    vol.Optional(CONF_PROFILES, default=[]): PROFILES_SELECTOR,
                    **_write_schema_fields({}),
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input=None):
        entry = self._get_reconfigure_entry()
        errors = {}
        if user_input is not None:
            values = dict(entry.data)
            values[CONF_MOONRAKER_URL] = user_input[CONF_MOONRAKER_URL].strip()
            # Blank secrets keep the stored values; they are never shown.
            if user_input.get(CONF_MOONRAKER_API_KEY, "").strip():
                values[CONF_MOONRAKER_API_KEY] = user_input[
                    CONF_MOONRAKER_API_KEY
                ].strip()
            if user_input.get(CONF_MCP_TOKEN, "").strip():
                values[CONF_MCP_TOKEN] = user_input[CONF_MCP_TOKEN].strip()
            error = _validate(values)
            if error is None:
                error = await self._async_check_connection(values)
            if error is None:
                return self.async_update_reload_and_abort(
                    entry, data=values, reason="reconfigure_successful"
                )
            errors["base"] = error
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_MOONRAKER_URL,
                        default=entry.data.get(
                            CONF_MOONRAKER_URL, DEFAULT_MOONRAKER_URL
                        ),
                    ): str,
                    vol.Optional(CONF_MOONRAKER_API_KEY, default=""): PASSWORD,
                    vol.Optional(CONF_MCP_TOKEN, default=""): PASSWORD,
                }
            ),
            errors=errors,
        )

    async def _async_check_connection(self, values):
        """Best-effort read-only probe; an offline printer does not block.

        Only an authentication rejection is an error, because that will
        not fix itself when the printer is switched on.
        """
        from . import _make_transport

        client = MoonrakerClient(
            _make_transport(self.hass),
            values[CONF_MOONRAKER_URL],
            values.get(CONF_MOONRAKER_API_KEY, ""),
        )
        try:
            await client.get_result("/server/info")
        except MoonrakerError as exc:
            if "authentication" in str(exc):
                return "invalid_auth"
        return None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return MoonrakerMCPOptionsFlow()


class MoonrakerMCPOptionsFlow(OptionsFlow):
    """Edit read-only profiles and Safe Print write permissions."""

    async def async_step_init(self, user_input=None):
        current = {**self.config_entry.data, **self.config_entry.options}
        paths = TunnelPaths(
            self.hass.config.path(".storage", DOMAIN, "tunnel")
        )
        if user_input is not None:
            profiles = user_input.get(CONF_PROFILES, [])
            write_values = _write_values(
                user_input.get(CONF_SAFE_PRINT_PERMISSIONS, [])
            )
            write_permissions = {
                key: write_values[key] for key in WRITE_PERMISSION_KEYS
            }
            enable_tunnel = bool(user_input.get(CONF_ENABLE_TUNNEL, False))
            tunnel_id = user_input.get(CONF_TUNNEL_ID, "").strip()
            tunnel_key = user_input.get(CONF_TUNNEL_API_KEY, "").strip()
            error = None
            try:
                allowed_tools(profiles, write_permissions)
            except ValueError:
                error = "invalid_profiles"
            if error is None and (enable_tunnel or tunnel_id):
                try:
                    validate_tunnel_id(tunnel_id)
                except TunnelError:
                    error = "invalid_tunnel_id"
            if error is None and tunnel_key:
                try:
                    validate_runtime_key(tunnel_key)
                except TunnelError:
                    error = "invalid_tunnel_key"
            if error is not None:
                return self.async_show_form(
                    step_id="init",
                    data_schema=self._schema(current),
                    errors={"base": error},
                    description_placeholders=self._placeholders(paths),
                )
            if tunnel_key:
                # Stored as a private file, never in entry options.
                await self.hass.async_add_executor_job(
                    paths.store_key, tunnel_key
                )
            data = {
                **self.config_entry.options,
                CONF_PROFILES: profiles,
                **write_values,
                CONF_ENABLE_TUNNEL: enable_tunnel,
                CONF_TUNNEL_ID: tunnel_id,
            }
            data.pop(CONF_TUNNEL_API_KEY, None)
            return self.async_create_entry(title="", data=data)
        return self.async_show_form(
            step_id="init",
            data_schema=self._schema(current),
            description_placeholders=self._placeholders(paths),
        )

    def _placeholders(self, paths):
        runtime = getattr(self.config_entry, "runtime_data", None)
        tunnel = getattr(runtime, "tunnel", None)
        state = tunnel.state if tunnel is not None else "stopped"
        return {
            "tunnel_status": state,
            "tunnel_key_stored": "✓" if paths.has_key() else "—",
            "tunnel_binary": "✓" if paths.binary.is_file() else "—",
        }

    @staticmethod
    def _schema(current):
        return vol.Schema(
            {
                vol.Optional(
                    CONF_PROFILES,
                    default=list(current.get(CONF_PROFILES, [])),
                ): PROFILES_SELECTOR,
                **_write_schema_fields(current),
                vol.Optional(
                    CONF_ENABLE_TUNNEL,
                    default=bool(current.get(CONF_ENABLE_TUNNEL, False)),
                ): bool,
                vol.Optional(
                    CONF_TUNNEL_ID,
                    default=current.get(CONF_TUNNEL_ID, ""),
                ): str,
                vol.Optional(CONF_TUNNEL_API_KEY, default=""): PASSWORD,
            }
        )
