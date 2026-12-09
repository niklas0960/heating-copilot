"""Number platform for readings, rollback hours, history correction & archive import."""

from __future__ import annotations

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTime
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
    
    entities: list[NumberEntity] = []
    
    # 1. Aktuelle Ablesungen pro Raum
    for rid, room in coordinator.rooms.items():
        entities.append(TechemReadingInput(coordinator, entry, rid, room.name))

    # 2. Globale Steuerungs-Elemente
    entities.extend([
        RollbackHoursInput(coordinator, entry),
        HistoryCorrectionInput(coordinator, entry),
    ])

    # 3. Archiv-Eingaben pro Raum
    for rid, room in coordinator.rooms.items():
        entities.append(ArchiveRoomUnitsInput(coordinator, entry, rid, room.name))
        entities.append(ArchiveRoomCostInput(coordinator, entry, rid, room.name))

    async_add_entities(entities)


class TechemReadingInput(CoordinatorEntity[HeatingCopilotCoordinator], NumberEntity):
    _attr_has_entity_name = True
    _attr_name = "Aktueller Stand"
    _attr_icon = "mdi:numeric"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0.0
    _attr_native_max_value = 999999.0
    _attr_native_step = 1.0

    def __init__(
        self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry,
        room_id: str, room_name: str,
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
        if self._room_id in self.coordinator.rooms:
            return float(self.coordinator.rooms[self._room_id].pending_reading)
        return 0.0

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_pending_reading(self._room_id, value)


class ArchiveRoomUnitsInput(CoordinatorEntity[HeatingCopilotCoordinator], NumberEntity):
    _attr_has_entity_name = True
    _attr_name = "Archiv Einheiten"  # Wird für jeden Raum angelegt
    _attr_icon = "mdi:counter"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0.0
    _attr_native_max_value = 999999.0
    _attr_native_step = 1.0

    def __init__(
        self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry,
        room_id: str, room_name: str,
    ) -> None:
        super().__init__(coordinator)
        self._room_id = room_id
        self._attr_unique_id = f"{entry.entry_id}_{room_id}_archive_units_input"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_{room_id}")},
            name=f"Copilot {room_name}",
            via_device=(DOMAIN, entry.entry_id),
            manufacturer="Custom",
            model="Raum Lernmodell",
        )

    @property
    def native_value(self) -> float:
        return float(self.coordinator.archive_room_units.get(self._room_id, 0.0))

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_archive_room_units(self._room_id, value)


class ArchiveRoomCostInput(CoordinatorEntity[HeatingCopilotCoordinator], NumberEntity):
    _attr_has_entity_name = True
    _attr_name = "Archiv Kosten"
    _attr_icon = "mdi:currency-eur"
    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = "EUR"
    _attr_native_min_value = 0.0
    _attr_native_max_value = 99999.0
    _attr_native_step = 0.01

    def __init__(
        self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry,
        room_id: str, room_name: str,
    ) -> None:
        super().__init__(coordinator)
        self._room_id = room_id
        self._attr_unique_id = f"{entry.entry_id}_{room_id}_archive_cost_input"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_{room_id}")},
            name=f"Copilot {room_name}",
            via_device=(DOMAIN, entry.entry_id),
            manufacturer="Custom",
            model="Raum Lernmodell",
        )

    @property
    def native_value(self) -> float:
        return round(float(self.coordinator.archive_room_costs.get(self._room_id, 0.0)), 2)

    async def async_set_native_value(self, value: float) -> None:
        await self.coordinator.async_set_archive_room_cost(self._room_id, value)


class RollbackHoursInput(CoordinatorEntity[HeatingCopilotCoordinator], NumberEntity):
    _attr_has_entity_name = True
    _attr_name = "Zuruecksetzen Zeitraum"
    _attr_icon = "mdi:history"
    _attr_mode = NumberMode.BOX
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_native_min_value = 1.0
    _attr_native_max_value = 24.0
    _attr_native_step = 1.0

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_rollback_hours"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Heating Copilot",
            manufacturer="Custom",
            model="Lokaler ML & Techem Manager",
        )

    @property
    def native_value(self) -> float:
        return float(self.coordinator.rollback_hours)

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.rollback_hours = max(1.0, min(24.0, float(value)))
        self.async_write_ha_state()


class HistoryCorrectionInput(CoordinatorEntity[HeatingCopilotCoordinator], NumberEntity):
    _attr_has_entity_name = True
    _attr_name = "Historie Korrekturwert"
    _attr_icon = "mdi:pencil-box-outline"
    _attr_mode = NumberMode.BOX
    _attr_native_min_value = 0.0
    _attr_native_max_value = 999999.0
    _attr_native_step = 1.0

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_history_correction_value"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Heating Copilot",
            manufacturer="Custom",
            model="Lokaler ML & Techem Manager",
        )

    @property
    def native_value(self) -> float:
        return float(self.coordinator.history_correction_value)

    async def async_set_native_value(self, value: float) -> None:
        self.coordinator.history_correction_value = float(value)
        self.async_write_ha_state()
