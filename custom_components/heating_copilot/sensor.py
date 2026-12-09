"""Sensor platform for Heating Copilot & Techem Manager."""

from __future__ import annotations

from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfPower, UnitOfTime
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
    entities: list[SensorEntity] = [
        CopilotGlobalSensor(
            coordinator, entry, "cost_today", "Heizkosten Heute",
            "mdi:calendar-today", "EUR", SensorDeviceClass.MONETARY, SensorStateClass.TOTAL,
        ),
        CopilotGlobalSensor(
            coordinator, entry, "cost_month", "Heizkosten Monat",
            "mdi:calendar-month", "EUR", SensorDeviceClass.MONETARY, SensorStateClass.TOTAL,
        ),
        CopilotGlobalSensor(
            coordinator, entry, "cost_ytd", "Heizkosten bisher",
            "mdi:cash-multiple", "EUR", SensorDeviceClass.MONETARY, SensorStateClass.TOTAL,
            include_reports=True,
        ),
        CopilotGlobalSensor(
            coordinator, entry, "annual_forecast", "Jahresprognose",
            "mdi:chart-timeline-variant", "EUR", None, SensorStateClass.MEASUREMENT,
        ),
        CopilotGlobalSensor(
            coordinator, entry, "balance_ytd", "Budget Bilanz",
            "mdi:scale-balance", "EUR", None, SensorStateClass.MEASUREMENT,
        ),
        CopilotGlobalSensor(
            coordinator, entry, "total_units", "Techem Einheiten Gesamt",
            "mdi:counter", "Einh.", None, SensorStateClass.TOTAL_INCREASING,
        ),
        CopilotGlobalSensor(
            coordinator, entry, "learning_progress", "Lernfortschritt Gesamt",
            "mdi:brain", PERCENTAGE, None, SensorStateClass.MEASUREMENT,
        ),
        CopilotGlobalSensor(
            coordinator, entry, "forecast_accuracy", "Prognose Genauigkeit",
            "mdi:target", PERCENTAGE, None, SensorStateClass.MEASUREMENT,
        ),
        CopilotGlobalSensor(
            coordinator, entry, "days_since_reading", "Tage seit Ablesung",
            "mdi:calendar-clock", UnitOfTime.DAYS, None, SensorStateClass.MEASUREMENT,
        ),
        CopilotGlobalSensor(
            coordinator, entry, "weather_status", "Wetter-Vorlauf Status",
            "mdi:weather-partly-cloudy", None, None, None,
        ),
        CopilotGlobalSensor(
            coordinator, entry, "next_tip_summary", "Naechster Scheduler Tipp",
            "mdi:lightbulb-auto", None, None, None,
        ),
    ]

    for rid, room in coordinator.rooms.items():
        r_name = room.name
        entities.extend(
            [
                CopilotRoomSensor(
                    coordinator, entry, rid, r_name, "cost_eur", "Kosten",
                    "mdi:currency-eur", "EUR", SensorDeviceClass.MONETARY, SensorStateClass.TOTAL,
                ),
                CopilotRoomSensor(
                    coordinator, entry, rid, r_name, "yearly_units", "Einheiten",
                    "mdi:counter", "Einh.", None, SensorStateClass.TOTAL_INCREASING,
                ),
                CopilotRoomSensor(
                    coordinator, entry, rid, r_name, "learning_pct", "Lernfortschritt",
                    "mdi:brain", PERCENTAGE, None, SensorStateClass.MEASUREMENT,
                ),
                CopilotRoomSensor(
                    coordinator, entry, rid, r_name, "calibrated_watts", "Reale Leistung",
                    "mdi:flash", UnitOfPower.WATT, SensorDeviceClass.POWER, SensorStateClass.MEASUREMENT,
                ),
                CopilotRoomSensor(
                    coordinator, entry, rid, r_name, "heating_hours_week", "Heizstunden Woche",
                    "mdi:radiator", UnitOfTime.HOURS, SensorDeviceClass.DURATION, SensorStateClass.MEASUREMENT,
                ),
                CopilotRoomSensor(
                    coordinator, entry, rid, r_name, "preheat_min", "Vorlauf Empfehlung",
                    "mdi:clock-start", UnitOfTime.MINUTES, SensorDeviceClass.DURATION, SensorStateClass.MEASUREMENT,
                ),
                CopilotRoomSensor(
                    coordinator, entry, rid, r_name, "insulation_score", "Daemm Score",
                    "mdi:home-thermometer", "Pkt", None, SensorStateClass.MEASUREMENT,
                ),
            ]
        )

    async_add_entities(entities)


class CopilotGlobalSensor(CoordinatorEntity[HeatingCopilotCoordinator], SensorEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: HeatingCopilotCoordinator,
        entry: ConfigEntry,
        key: str,
        name: str,
        icon: str,
        unit: str | None,
        device_class: SensorDeviceClass | None,
        state_class: SensorStateClass | None,
        include_reports: bool = False,
    ) -> None:
        super().__init__(coordinator)
        self._key = key
        self._include_reports = include_reports
        self._attr_name = name
        self._attr_icon = icon
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._attr_unique_id = f"{entry.entry_id}_global_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name="Heating Copilot",
            manufacturer="Custom",
            model="Lokaler ML & Techem Manager",
        )

    @property
    def native_value(self) -> Any:
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get(self._key)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        if not self._include_reports or not self.coordinator.data:
            return None
        return {
            "tips_markdown": self.coordinator.data.get("tips_markdown", ""),
            "cost_table": self.coordinator.data.get("cost_table", ""),
            "ml_table": self.coordinator.data.get("ml_table", ""),
            "powercalc_table": self.coordinator.data.get("powercalc_table", ""),
            "ml_detail_markdown": self.coordinator.data.get("ml_detail_markdown", ""),
            "efficiency_markdown": self.coordinator.data.get("efficiency_markdown", ""),
            "scheduler_markdown": self.coordinator.data.get("scheduler_markdown", ""),
            "ventilation_markdown": self.coordinator.data.get("ventilation_markdown", ""),
            "history_markdown": self.coordinator.data.get("history_markdown", ""),
            "period_overview_markdown": self.coordinator.data.get("period_overview_markdown", ""),
        }


class CopilotRoomSensor(CoordinatorEntity[HeatingCopilotCoordinator], SensorEntity):
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: HeatingCopilotCoordinator,
        entry: ConfigEntry,
        room_id: str,
        room_name: str,
        key: str,
        name: str,
        icon: str,
        unit: str | None,
        device_class: SensorDeviceClass | None,
        state_class: SensorStateClass | None,
    ) -> None:
        super().__init__(coordinator)
        self._room_id = room_id
        self._key = key
        self._attr_name = name
        self._attr_icon = icon
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_state_class = state_class
        self._attr_unique_id = f"{entry.entry_id}_{room_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_{room_id}")},
            name=f"Copilot {room_name}",
            via_device=(DOMAIN, entry.entry_id),
            manufacturer="Custom",
            model="Raum Lernmodell",
        )

    @property
    def native_value(self) -> Any:
        if not self.coordinator.data:
            return None
        rooms = self.coordinator.data.get("rooms", {})
        return rooms.get(self._room_id, {}).get(self._key)
