"""Binary sensor platform for reminders, anomalies and ventilation coach."""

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
            AiringNeededBinarySensor(coordinator, entry),
            AiringDoneBinarySensor(coordinator, entry),
        ]
    )


class BaseCopilotBinary(CoordinatorEntity[HeatingCopilotCoordinator], BinarySensorEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Heating Copilot",
            manufacturer="Custom",
            model="Lokaler ML & Techem Manager",
        )


class ReadingDueBinarySensor(BaseCopilotBinary):
    _attr_name = "Ablesung faellig"
    _attr_icon = "mdi:bell-alert"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_reading_due"

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.data and self.coordinator.data.get("reading_due", False))


class ValveAnomalyBinarySensor(BaseCopilotBinary):
    _attr_name = "Ventil Anomalie"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_valve_anomaly"

    @property
    def is_on(self) -> bool:
        if not self.coordinator.data:
            return False
        rooms = self.coordinator.data.get("rooms", {})
        return any(bool(r.get("anomaly")) for r in rooms.values())


class AiringNeededBinarySensor(BaseCopilotBinary):
    _attr_name = "Lueften empfohlen"
    _attr_icon = "mdi:window-open-variant"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_airing_needed"

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.data and self.coordinator.data.get("airing_needed", False))


class AiringDoneBinarySensor(BaseCopilotBinary):
    _attr_name = "Lueftung beenden"
    _attr_icon = "mdi:window-closed-variant"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_airing_done"

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.data and self.coordinator.data.get("airing_done", False))
