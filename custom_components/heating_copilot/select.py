"""Select platform for scheduler tips, history records & archive year/period."""

from __future__ import annotations

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from .const import DOMAIN, MONTH_NAMES
from .coordinator import HeatingCopilotCoordinator


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: HeatingCopilotCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities(
        [
            TipSelect(coordinator, entry),
            HistoryEntrySelect(coordinator, entry),
            HistoryRoomSelect(coordinator, entry),
            ArchiveYearSelect(coordinator, entry),
            ArchiveStartMonthSelect(coordinator, entry),
            ArchiveEndMonthSelect(coordinator, entry),
            ArchiveEntrySelect(coordinator, entry),
        ]
    )


class BaseCopilotSelect(CoordinatorEntity[HeatingCopilotCoordinator], SelectEntity):
    _attr_has_entity_name = True

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Heating Copilot",
            manufacturer="Custom",
            model="Lokaler ML & Techem Manager",
        )


class TipSelect(BaseCopilotSelect):
    _attr_name = "Scheduler Tipp waehlen"
    _attr_icon = "mdi:lightbulb-outline"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_tip_select"

    @property
    def options(self) -> list[str]:
        if not self.coordinator.data:
            return ["Keine offenen Tipps"]
        return list(self.coordinator.data.get("tip_options", ["Keine offenen Tipps"]))

    @property
    def current_option(self) -> str | None:
        opts = self.options
        cur = self.coordinator.selected_tip_label
        return cur if cur in opts else (opts[0] if opts else None)

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_select_tip(option)


class HistoryEntrySelect(BaseCopilotSelect):
    _attr_name = "Historie Eintrag"
    _attr_icon = "mdi:history"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_history_entry_select"

    @property
    def options(self) -> list[str]:
        if not self.coordinator.data:
            return ["Noch keine Historie"]
        return list(self.coordinator.data.get("history_options", ["Noch keine Historie"]))

    @property
    def current_option(self) -> str | None:
        opts = self.options
        cur = self.coordinator.selected_history_label
        return cur if cur in opts else (opts[0] if opts else None)

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_select_history_entry(option)


class HistoryRoomSelect(BaseCopilotSelect):
    _attr_name = "Historie Raum"
    _attr_icon = "mdi:door"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_history_room_select"

    @property
    def options(self) -> list[str]:
        if not self.coordinator.data:
            return [r.name for r in self.coordinator.rooms.values()] or ["Raum"]
        return list(self.coordinator.data.get("room_options", ["Raum"]))

    @property
    def current_option(self) -> str | None:
        opts = self.options
        cur = self.coordinator.selected_history_room_name
        return cur if cur in opts else (opts[0] if opts else None)

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_select_history_room(option)


# ---------------- Archive Import / Delete Selectors ----------------

class ArchiveYearSelect(BaseCopilotSelect):
    _attr_name = "Archiv Jahr"
    _attr_icon = "mdi:calendar-star"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_archive_year_select"

    @property
    def options(self) -> list[str]:
        current_year = dt_util.now().year
        return [str(y) for y in range(2020, current_year + 2)]

    @property
    def current_option(self) -> str | None:
        return str(self.coordinator.archive_year)

    async def async_select_option(self, option: str) -> None:
        try:
            await self.coordinator.async_set_archive_year(int(option))
        except ValueError:
            pass


class ArchiveStartMonthSelect(BaseCopilotSelect):
    _attr_name = "Archiv Start-Monat"
    _attr_icon = "mdi:calendar-start"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_archive_start_month_select"

    @property
    def options(self) -> list[str]:
        return list(MONTH_NAMES)

    @property
    def current_option(self) -> str | None:
        return MONTH_NAMES[self.coordinator.archive_start_month - 1]

    async def async_select_option(self, option: str) -> None:
        if option in MONTH_NAMES:
            month = MONTH_NAMES.index(option) + 1
            await self.coordinator.async_set_archive_start_month(month)


class ArchiveEndMonthSelect(BaseCopilotSelect):
    _attr_name = "Archiv End-Monat"
    _attr_icon = "mdi:calendar-end"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_archive_end_month_select"

    @property
    def options(self) -> list[str]:
        return list(MONTH_NAMES)

    @property
    def current_option(self) -> str | None:
        return MONTH_NAMES[self.coordinator.archive_end_month - 1]

    async def async_select_option(self, option: str) -> None:
        if option in MONTH_NAMES:
            month = MONTH_NAMES.index(option) + 1
            await self.coordinator.async_set_archive_end_month(month)


class ArchiveEntrySelect(BaseCopilotSelect):
    _attr_name = "Archiv Eintrag waehlen"
    _attr_icon = "mdi:archive"

    def __init__(self, coordinator: HeatingCopilotCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_archive_entry_select"

    @property
    def options(self) -> list[str]:
        if not self.coordinator.data:
            return ["Kein Archiv"]
        return list(self.coordinator.data.get("archive_options", ["Kein Archiv"]))

    @property
    def current_option(self) -> str | None:
        opts = self.options
        cur = self.coordinator.selected_archive_label
        return cur if cur in opts else (opts[0] if opts else None)

    async def async_select_option(self, option: str) -> None:
        await self.coordinator.async_select_archive_label(option)
