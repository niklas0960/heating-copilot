"""Config flow for Heating Copilot & Techem Manager."""

from __future__ import annotations

from typing import Any
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from .const import (
    CONF_KWH_PER_UNIT,
    CONF_MONTHLY_FIXED_COST,
    CONF_MONTHLY_PREPAYMENT,
    CONF_NOTIFY_SERVICE,
    CONF_OUTDOOR_SENSOR,
    CONF_REMINDER_DAYS,
    CONF_ROOM_BASELINE,
    CONF_ROOM_CLIMATE,
    CONF_ROOM_CURRENT,
    CONF_ROOM_NAME,
    CONF_ROOM_POWERCALC,
    CONF_ROOM_WINDOW,
    CONF_ROOMS,
    CONF_UNIT_PRICE,
    DEFAULT_KWH_PER_UNIT,
    DEFAULT_MONTHLY_FIXED_COST,
    DEFAULT_MONTHLY_PREPAYMENT,
    DEFAULT_NOTIFY_SERVICE,
    DEFAULT_REMINDER_DAYS,
    DOMAIN,
)


def _general_schema(defaults: dict[str, Any]) -> vol.Schema:
    outdoor_key = (
        vol.Required(CONF_OUTDOOR_SENSOR, default=defaults[CONF_OUTDOOR_SENSOR])
        if defaults.get(CONF_OUTDOOR_SENSOR)
        else vol.Required(CONF_OUTDOOR_SENSOR)
    )
    return vol.Schema(
        {
            outdoor_key: selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor")
            ),
            vol.Required(
                CONF_UNIT_PRICE,
                default=float(defaults.get(CONF_UNIT_PRICE, 0.1657)),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0.01, max=2.0, step=0.0001, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Required(
                CONF_MONTHLY_FIXED_COST,
                default=float(defaults.get(CONF_MONTHLY_FIXED_COST, DEFAULT_MONTHLY_FIXED_COST)),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0.0, max=500.0, step=0.5, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Required(
                CONF_MONTHLY_PREPAYMENT,
                default=float(defaults.get(CONF_MONTHLY_PREPAYMENT, DEFAULT_MONTHLY_PREPAYMENT)),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0.0, max=1000.0, step=1.0, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Required(
                CONF_KWH_PER_UNIT,
                default=float(defaults.get(CONF_KWH_PER_UNIT, DEFAULT_KWH_PER_UNIT)),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0.5, max=10.0, step=0.1, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Required(
                CONF_REMINDER_DAYS,
                default=int(defaults.get(CONF_REMINDER_DAYS, DEFAULT_REMINDER_DAYS)),
            ): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=1, max=31, step=1, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Optional(
                CONF_NOTIFY_SERVICE,
                default=defaults.get(CONF_NOTIFY_SERVICE, DEFAULT_NOTIFY_SERVICE),
            ): str,
        }
    )


def _room_schema() -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_ROOM_NAME): str,
            vol.Required(CONF_ROOM_CLIMATE): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="climate")
            ),
            vol.Optional(CONF_ROOM_POWERCALC): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="sensor")
            ),
            vol.Optional(CONF_ROOM_WINDOW): selector.EntitySelector(
                selector.EntitySelectorConfig(domain="binary_sensor")
            ),
            vol.Required(CONF_ROOM_BASELINE, default=0.0): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0.0, max=999999.0, step=1.0, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Required(CONF_ROOM_CURRENT, default=0.0): selector.NumberSelector(
                selector.NumberSelectorConfig(
                    min=0.0, max=999999.0, step=1.0, mode=selector.NumberSelectorMode.BOX
                )
            ),
            vol.Optional("add_another", default=True): bool,
        }
    )


class HeatingCopilotConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Multi-step setup wizard for Heating Copilot."""

    VERSION = 1

    async def async_step_user(self, user_input: dict[str, Any] | None = None):
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()

        if user_input is not None:
            self._general = user_input
            self._rooms = []
            return await self.async_step_room()

        return self.async_show_form(step_id="user", data_schema=_general_schema({}))

    async def async_step_room(self, user_input: dict[str, Any] | None = None):
        if not hasattr(self, "_rooms"):
            self._rooms = []
        if not hasattr(self, "_general"):
            self._general = {}

        if user_input is not None:
            add_another = bool(user_input.pop("add_another", False))
            self._rooms.append(user_input)
            if add_another and len(self._rooms) < 12:
                return await self.async_step_room()
            data = {**self._general, CONF_ROOMS: self._rooms}
            return self.async_create_entry(title="Heating Copilot & Techem", data=data)

        return self.async_show_form(
            step_id="room",
            data_schema=_room_schema(),
            description_placeholders={"count": str(len(self._rooms) + 1)},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return HeatingCopilotOptionsFlow()


class HeatingCopilotOptionsFlow(config_entries.OptionsFlow):
    """Update billing settings and reminders in UI."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None):
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        current = {**self.config_entry.data, **self.config_entry.options}
        return self.async_show_form(step_id="init", data_schema=_general_schema(current))
