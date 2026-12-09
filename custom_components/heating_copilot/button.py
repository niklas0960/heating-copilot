"""Button platform for booking readings, tip actions, history edits/deletes & resets."""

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
    async_add_entities(
        [
            BookReadingsButton(coordinator, entry),
            ApplySelectedTipButton(coordinator, entry),
            SnoozeSelectedTipButton(coordinator, entry),
            ApplyHistoryCorrectionButton(coordinator, entry),
            DeleteHistoryEntryButton(coordinator, entry),
            ResetHoursButton(coordinator, entry),
            ResetAllButton(coordinator, entry),
        ]
    )


class BaseCopilotButton(CoordinatorEntity[HeatingCopilotCoordinator], ButtonEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Heating Copilot",
            manufacturer="Custom",
            model="Lokaler ML & Techem Manager",
        )


class BookReadingsButton(BaseCopilotButton):
    _attr_name = "Ablesung verbuchen"
    _attr_icon = "mdi:check-decagram"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_book_readings"

    async def async_press(self) -> None:
        await self.coordinator.async_book_all_readings()


class ApplySelectedTipButton(BaseCopilotButton):
    _attr_name = "Ausgewaehlten Tipp uebernehmen"
    _attr_icon = "mdi:calendar-check"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_apply_selected_tip"

    async def async_press(self) -> None:
        await self.coordinator.async_apply_selected_tip()


class SnoozeSelectedTipButton(BaseCopilotButton):
    _attr_name = "Tipp 14 Tage ausblenden"
    _attr_icon = "mdi:eye-off-outline"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_snooze_selected_tip"

    async def async_press(self) -> None:
        await self.coordinator.async_snooze_selected_tip()


class ApplyHistoryCorrectionButton(BaseCopilotButton):
    _attr_name = "Historie Korrektur anwenden"
    _attr_icon = "mdi:database-edit"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_apply_history_correction"

    async def async_press(self) -> None:
        await self.coordinator.async_apply_history_correction()


class DeleteHistoryEntryButton(BaseCopilotButton):
    _attr_name = "Historie Eintrag loeschen"
    _attr_icon = "mdi:database-remove"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_delete_history_entry"

    async def async_press(self) -> None:
        await self.coordinator.async_delete_history_entry()


class ResetHoursButton(BaseCopilotButton):
    _attr_name = "Letzte Stunden verwerfen"
    _attr_icon = "mdi:backup-restore"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_reset_hours"

    async def async_press(self) -> None:
        await self.coordinator.async_reset_ml_hours()


class ResetAllButton(BaseCopilotButton):
    _attr_name = "Lernen komplett zuruecksetzen"
    _attr_icon = "mdi:delete-alert"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_reset_all"

    async def async_press(self) -> None:
        await self.coordinator.async_reset_ml_all()
