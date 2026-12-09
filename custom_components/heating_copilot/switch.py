"""Switch platform for adaptive weather preheating."""

from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import HeatingCopilotCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: HeatingCopilotCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([AdaptiveWeatherSwitch(coordinator, entry)])


class AdaptiveWeatherSwitch(CoordinatorEntity[HeatingCopilotCoordinator], SwitchEntity):
    """Enable/disable predictive weather schedule override."""

    _attr_has_entity_name = True
    _attr_name = "Adaptiver Wetter-Vorlauf"
    _attr_icon = "mdi:weather-partly-cloudy"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_adaptive_weather_switch"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Heating Copilot",
            manufacturer="Custom",
            model="Lokaler ML & Techem Manager",
        )

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.adaptive_weather_enabled)

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_set_adaptive_weather(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_set_adaptive_weather(False)
