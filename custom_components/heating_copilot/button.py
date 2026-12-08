"""Button platform for booking Techem readings."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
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
    async_add_entities([BookReadingsButton(coordinator, entry)])


class BookReadingsButton(CoordinatorEntity[HeatingCopilotCoordinator], ButtonEntity):
    """Book all entered Techem readings and recalibrate."""

    _attr_has_entity_name = True
    _attr_name = "Ablesung verbuchen"
    _attr_icon = "mdi:check-decagram"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_book_readings"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Heating Copilot",
            manufacturer="Custom",
            model="Lokaler ML & Techem Manager",
        )

    async def async_press(self) -> None:
        await self.coordinator.async_book_all_readings()
