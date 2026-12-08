"""Number platform for entering current Techem readings."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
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
    entities = [
        TechemReadingInput(coordinator, entry, rid, r_data["name"])
        for rid, r_data in coordinator.data.get("rooms", {}).items()
    ]
    async_add_entities(entities)


class TechemReadingInput(CoordinatorEntity[HeatingCopilotCoordinator], NumberEntity):
    """Box input for current Techem display value."""

    _attr_has_entity_name = True
    _attr_name = "Aktueller Stand"
    _attr_icon = "mdi:numeric"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0.0
    _attr_native_max_value = 999999.0
    _attr_native_step = 1.0

    def __init__(
        self,
        coordinator: HeatingCopilotCoordinator,
        entry: ConfigEntry,
        room_id: str,
        room_name: str,
    ) -> None:
        super().__init__(coordinator)
        self._room_id = room_id
        self._attr_unique_id = f"{entry.entry_id}_{room_id}_reading_input"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_{room_id}")},
            name=f"Copilot {room_name}",
            via_device=(DOMAIN, entry.entry_id),
            manufacturer="Custom",
            model="Raum Lernmodell",
        )

    @property
    def native_value(self) -> float:
        return float(
            self.coordinator.data.get("rooms", {}).get(self._room_id, {}).get("pending_reading", 0.0)
        )

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_pending_reading(self._room_id, value)
