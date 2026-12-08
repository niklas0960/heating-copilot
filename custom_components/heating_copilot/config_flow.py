"""Config flow for Heating Copilot & Techem Manager."""

from __future__ import annotations

from typing import Any
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import HomeAssistant, callback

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


def _general_schema(hass: HomeAssistant, defaults: dict[str, Any]) -> vol.Schema:
    temp_sensors = sorted(
        eid
        for eid in hass.states.async_entity_ids("sensor")
        if (st := hass.states.get(eid)) and st.attributes.get("device_class") == "temperature"
    )
    if not temp_sensors:
        temp_sensors = sorted(hass.states.async_entity_ids("sensor"))

    default_outdoor = defaults.get(CONF_OUTDOOR_SENSOR)
    if not default_outdoor:
        default_outdoor = (
            "sensor.aussentemperatur"
            if "sensor.aussentemperatur" in temp_sensors
            else (temp_sensors[0] if temp_sensors else "")
        )

    return vol.Schema(
        {
            vol.Required(CONF_OUTDOOR_SENSOR, default=default_outdoor): vol.In(temp_sensors) if temp_sensors else str,
            vol.Required(CONF_UNIT_PRICE, default=float(defaults.get(CONF_UNIT_PRICE, 0.1657))): vol.Coerce(float),
            vol.Required(CONF_MONTHLY_FIXED_COST, default=float(defaults.get(CONF_MONTHLY_FIXED_COST, DEFAULT_MONTHLY_FIXED_COST))): vol.Coerce(float),
            vol.Required(CONF_MONTHLY_PREPAYMENT, default=float(defaults.get(CONF_MONTHLY_PREPAYMENT, DEFAULT_MONTHLY_PREPAYMENT))): vol.Coerce(float),
            vol.Required(CONF_KWH_PER_UNIT, default=float(defaults.get(CONF_KWH_PER_UNIT, DEFAULT_KWH_PER_UNIT))): vol.Coerce(float),
            vol.Required(CONF_REMINDER_DAYS, default=int(defaults.get(CONF_REMINDER_DAYS, DEFAULT_REMINDER_DAYS))): vol.Coerce(int),
            vol.Optional(CONF_NOTIFY_SERVICE, default=str(defaults.get(CONF_NOTIFY_SERVICE, DEFAULT_NOTIFY_SERVICE))): str,
        }
    )


def _room_schema(hass: HomeAssistant) -> vol.Schema:
    climates = sorted(hass.states.async_entity_ids("climate"))
    power_sensors = [""] + sorted(
        eid
        for eid in hass.states.async_entity_ids("sensor")
        if (st := hass.states.get(eid))
        and (
            st.attributes.get("device_class") == "power"
            or "power" in eid
            or "leistung" in eid
        )
    )
    window_sensors = [""] + sorted(
        eid
        for eid in hass.states.async_entity_ids("binary_sensor")
        if (st := hass.states.get(eid))
        and (
            st.attributes.get("device_class") in ("door", "window", "opening", "garage_door")
            or "oeffnungen" in eid
            or "window" in eid
            or "door" in eid
            or "fenster" in eid
            or "tur" in eid
        )
    )

    return vol.Schema(
        {
            vol.Required(CONF_ROOM_NAME): str,
            vol.Required(CONF_ROOM_CLIMATE): vol.In(climates) if climates else str,
            vol.Optional(CONF_ROOM_POWERCALC, default=""): vol.In(power_sensors),
            vol.Optional(CONF_ROOM_WINDOW, default=""): vol.In(window_sensors),
            vol.Required(CONF_ROOM_BASELINE, default=0.0): vol.Coerce(float),
            vol.Required(CONF_ROOM_CURRENT, default=0.0): vol.Coerce(float),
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

        return self.async_show_form(step_id="user", data_schema=_general_schema(self.hass, {}))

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
            data_schema=_room_schema(self.hass),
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
        return self.async_show_form(step_id="init", data_schema=_general_schema(self.hass, current))
