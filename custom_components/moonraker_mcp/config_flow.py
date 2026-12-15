"""Config flow for Moonraker MCP (read-only phase A)."""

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
    DEFAULT_MOONRAKER_URL,
    DOMAIN,
)
from .policy import PROFILE_NAMES, allowed_tools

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
    return None


class MoonrakerMCPConfigFlow(ConfigFlow, domain=DOMAIN):
    """Configure a single read-only Moonraker MCP instance."""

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
    """Edit the optional read-only profiles."""

    async def async_step_init(self, user_input=None):
        if user_input is not None:
            profiles = user_input.get(CONF_PROFILES, [])
            try:
                allowed_tools(profiles)
            except ValueError:
                return self.async_show_form(
                    step_id="init",
                    data_schema=self._schema(profiles),
                    errors={"base": "invalid_profiles"},
                )
            return self.async_create_entry(
                title="", data={CONF_PROFILES: profiles}
            )
        current = self.config_entry.options.get(
            CONF_PROFILES, self.config_entry.data.get(CONF_PROFILES, [])
        )
        return self.async_show_form(step_id="init", data_schema=self._schema(current))

    @staticmethod
    def _schema(current):
        return vol.Schema(
            {vol.Optional(CONF_PROFILES, default=list(current)): PROFILES_SELECTOR}
        )
