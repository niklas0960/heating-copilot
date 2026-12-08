"""Binary sensor platform for reading reminders and valve anomalies."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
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
            ReadingDueBinarySensor(coordinator, entry),
            ValveAnomalyBinarySensor(coordinator, entry),
        ]
    )


class ReadingDueBinarySensor(CoordinatorEntity[HeatingCopilotCoordinator], BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_name = "Ablesung faellig"
    _attr_icon = "mdi:bell-alert"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_reading_due"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Heating Copilot",
            manufacturer="Custom",
            model="Lokaler ML & Techem Manager",
        )

    @property
    def is_on(self) -> bool:
        if not self.coordinator.data:
            return False
        return bool(self.coordinator.data.get("reading_due", False))


class ValveAnomalyBinarySensor(CoordinatorEntity[HeatingCopilotCoordinator], BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_name = "Ventil Anomalie"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_valve_anomaly"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Heating Copilot",
            manufacturer="Custom",
            model="Lokaler ML & Techem Manager",
        )

    @property
    def is_on(self) -> bool:
        if not self.coordinator.data:
            return False
        rooms = self.coordinator.data.get("rooms", {})
        return any(bool(r.get("anomaly")) for r in rooms.values())
