"""Switch platform for weather preheating, ML reset lock & history edit lock."""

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
    async_add_entities(
        [
            AdaptiveWeatherSwitch(coordinator, entry),
            ResetUnlockSwitch(coordinator, entry),
            HistoryUnlockSwitch(coordinator, entry),
        ]
    )


class BaseCopilotSwitch(CoordinatorEntity[HeatingCopilotCoordinator], SwitchEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Heating Copilot",
            manufacturer="Custom",
            model="Lokaler ML & Techem Manager",
        )


class AdaptiveWeatherSwitch(BaseCopilotSwitch):
    _attr_name = "Adaptiver Wetter-Vorlauf"
    _attr_icon = "mdi:weather-partly-cloudy"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_adaptive_weather_switch"

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.adaptive_weather_enabled)

    async def async_turn_on(self, **kwargs) -> None:
        await self.coordinator.async_set_adaptive_weather(True)

    async def async_turn_off(self, **kwargs) -> None:
        await self.coordinator.async_set_adaptive_weather(False)


class ResetUnlockSwitch(BaseCopilotSwitch):
    _attr_name = "Reset entsperren"
    _attr_icon = "mdi:lock-open-alert"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_reset_unlock"

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.reset_unlocked)

    async def async_turn_on(self, **kwargs) -> None:
        self.coordinator.reset_unlocked = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        self.coordinator.reset_unlocked = False
        self.async_write_ha_state()


class HistoryUnlockSwitch(BaseCopilotSwitch):
    _attr_name = "Historie entsperren"
    _attr_icon = "mdi:database-lock"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_history_unlock"

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.history_unlock)

    async def async_turn_on(self, **kwargs) -> None:
        self.coordinator.history_unlock = True
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs) -> None:
        self.coordinator.history_unlock = False
        self.async_write_ha_state()
