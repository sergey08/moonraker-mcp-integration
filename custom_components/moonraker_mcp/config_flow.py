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
    CONF_MCP_TOKEN,
    CONF_MOONRAKER_API_KEY,
    CONF_MOONRAKER_URL,
    CONF_PROFILES,
    CONF_SAFE_PRINT_PERMISSIONS,
    DEFAULT_MOONRAKER_URL,
    DOMAIN,
    WRITE_PERMISSION_KEYS,
)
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
        if user_input is not None:
            profiles = user_input.get(CONF_PROFILES, [])
            write_values = _write_values(
                user_input.get(CONF_SAFE_PRINT_PERMISSIONS, [])
            )
            write_permissions = {
                key: write_values[key] for key in WRITE_PERMISSION_KEYS
            }
            try:
                allowed_tools(profiles, write_permissions)
            except ValueError:
                return self.async_show_form(
                    step_id="init",
                    data_schema=self._schema(
                        {**current, **write_values, CONF_PROFILES: profiles}
                    ),
                    errors={"base": "invalid_profiles"},
                )
            # Preserve any other stored options instead of replacing
            # the whole options dict.
            data = {
                **self.config_entry.options,
                CONF_PROFILES: profiles,
                **write_values,
            }
            return self.async_create_entry(title="", data=data)
        return self.async_show_form(
            step_id="init", data_schema=self._schema(current)
        )

    @staticmethod
    def _schema(current):
        return vol.Schema(
            {
                vol.Optional(
                    CONF_PROFILES,
                    default=list(current.get(CONF_PROFILES, [])),
                ): PROFILES_SELECTOR,
                **_write_schema_fields(current),
            }
        )
