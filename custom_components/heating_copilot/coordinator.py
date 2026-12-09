"""Coordinator v2.2: Auto-Rollover, flexible Archiv-Imports, Overflow-safe History."""

from __future__ import annotations

import calendar
from datetime import datetime, timedelta
import logging
import re
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    AUTO_ROLLOVER_MAX_NEW,
    AUTO_ROLLOVER_MIN_OLD,
    CONF_KWH_PER_UNIT,
    CONF_MONTHLY_FIXED_COST,
    CONF_MONTHLY_PREPAYMENT,
    CONF_NOTIFY_SERVICE,
    CONF_OUTDOOR_SENSOR,
    CONF_REMINDER_DAYS,
    CONF_ROOM_BASELINE,
    CONF_ROOM_CLIMATE,
    CONF_ROOM_CURRENT,
    CONF_ROOM_NAME,
    CONF_ROOM_POWERCALC,
    CONF_ROOM_WINDOW,
    CONF_ROOM_WINDOWS,
    CONF_ROOMS,
    CONF_UNIT_PRICE,
    DEFAULT_KWH_PER_UNIT,
    DEFAULT_MONTHLY_FIXED_COST,
    DEFAULT_MONTHLY_PREPAYMENT,
    DEFAULT_NOTIFY_SERVICE,
    DEFAULT_REMINDER_DAYS,
    DEFAULT_UNIT_PRICE,
    DOMAIN,
    MAX_TECHEM_COUNTER,
    MONTH_NAMES,
    MONTH_SHORT,
    STORAGE_KEY,
    STORAGE_VERSION,
    VDI_MONTHLY_WEIGHTS,
)
from .ml_engine import RoomMLState

_LOGGER = logging.getLogger(__name__)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "room"


class HeatingCopilotCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Manage local ML, archive imports (per-year/per-period), auto-rollover & history."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=timedelta(seconds=60))
        self.entry = entry
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.rooms: dict[str, RoomMLState] = {}
        self._last_tick: datetime = dt_util.utcnow()
        self._last_reminder_sent: datetime | None = None
        self._unsub_state: Any = None

        self.adaptive_weather_enabled: bool = True
        self._last_forecast_fetch: datetime | None = None
        self._forecast_temp: float | None = None
        self._forecast_sunny: bool = False
        self._forecast_summary: str = "Warte auf Wetterdaten..."
        self._weather_action_status: str = "Bereit"
        self._preheated_triggers: dict[str, str] = {}

        self._last_airing_notify: dict[str, datetime] = {}
        self._pending_actionable_tips: list[dict[str, Any]] = []
        self.snoozed_tips: dict[str, str] = {}
        self.selected_tip_label: str = ""

        self.reading_history: list[dict[str, Any]] = []
        self.annual_archives: list[dict[str, Any]] = []
        self.selected_history_label: str = ""
        self.selected_history_room_name: str = ""
        self.history_correction_value: float = 0.0
        self.history_unlock: bool = False

        # Manual archive-import state (per-year + per-period + per-room)
        self.archive_year: int = dt_util.now().year - 1
        self.archive_start_month: int = 1
        self.archive_end_month: int = 12
        self.archive_units: float = 0.0
        self.archive_cost_eur: float = 0.0
        self.archive_room_units: dict[str, float] = {}
        self.archive_room_costs: dict[str, float] = {}
        self.selected_archive_label: str = ""

        # Auto-rollover tracking
        self._last_auto_rollover_year: int = 0

        self.current_day_str: str = dt_util.now().strftime("%Y-%m-%d")
        self.current_month_str: str = dt_util.now().strftime("%Y-%m")
        self.daily_units_acc: float = 0.0
        self.monthly_units_acc: float = 0.0

        self.rollback_hours: float = 2.0
        self.reset_unlocked: bool = False

    def _opt(self, key: str, default: Any) -> Any:
        return self.entry.options.get(key, self.entry.data.get(key, default))

    def _get_outdoor_temp(self) -> float:
        ent = self._opt(CONF_OUTDOOR_SENSOR, "")
        st = self.hass.states.get(ent) if ent else None
        if st and st.state not in ("unavailable", "unknown", "none"):
            try:
                return float(st.state)
            except ValueError:
                pass
        return 5.0

    @staticmethod
    def _format_period(arc: dict) -> str:
        sm = int(arc.get("start_month", 1))
        em = int(arc.get("end_month", 12))
        if sm == 1 and em == 12:
            return "Jan-Dez"
        return f"{MONTH_SHORT[sm - 1]}-{MONTH_SHORT[em - 1]}"

    def _discover_air_sensors(self) -> None:
        ent_reg = er.async_get(self.hass)
        dev_reg = dr.async_get(self.hass)

        for room in self.rooms.values():
            c_ent = ent_reg.async_get(room.climate_entity)
            if not c_ent:
                continue
            area_id = c_ent.area_id
            if not area_id and c_ent.device_id:
                dev = dev_reg.async_get(c_ent.device_id)
                area_id = dev.area_id if dev else None
            if not area_id:
                continue

            for entry in ent_reg.entities.values():
                if entry.domain != "sensor" or entry.disabled_by is not None:
                    continue
                e_area = entry.area_id
                if not e_area and entry.device_id:
                    d = dev_reg.async_get(entry.device_id)
                    e_area = d.area_id if d else None
                if e_area != area_id:
                    continue

                st = self.hass.states.get(entry.entity_id)
                dc = (
                    (st.attributes.get("device_class") if st else None)
                    or entry.device_class
                    or entry.original_device_class
                )
                if dc == "carbon_dioxide" and not room.co2_entity:
                    room.co2_entity = entry.entity_id
                elif dc == "humidity" and not room.humidity_entity:
                    room.humidity_entity = entry.entity_id

    async def async_initialize(self) -> None:
        try:
            stored = await self._store.async_load()
        except Exception as err:
            _LOGGER.error("Fehler beim Laden des Speichers: %s", err)
            stored = None

        saved_rooms: dict[str, Any] = {}
        if isinstance(stored, dict):
            saved_rooms = stored.get("rooms", {})
            rem_iso = stored.get("last_reminder_sent")
            if rem_iso:
                self._last_reminder_sent = dt_util.parse_datetime(rem_iso)
            self.adaptive_weather_enabled = bool(stored.get("adaptive_weather_enabled", True))
            self.reading_history = list(stored.get("reading_history", []))
            self.annual_archives = list(stored.get("annual_archives", []))
            self.snoozed_tips = dict(stored.get("snoozed_tips", {}))
            self.current_day_str = str(stored.get("current_day_str", self.current_day_str))
            self.current_month_str = str(stored.get("current_month_str", self.current_month_str))
            self.daily_units_acc = float(stored.get("daily_units_acc", 0.0))
            self.monthly_units_acc = float(stored.get("monthly_units_acc", 0.0))
            
            self.archive_year = int(stored.get("archive_year", self.archive_year))
            self.archive_start_month = int(stored.get("archive_start_month", 1))
            self.archive_end_month = int(stored.get("archive_end_month", 12))
            self.archive_units = float(stored.get("archive_units", 0.0))
            self.archive_cost_eur = float(stored.get("archive_cost_eur", 0.0))
            self._last_auto_rollover_year = int(stored.get("last_auto_rollover_year", 0))

        now_iso = dt_util.utcnow().isoformat()
        for idx, cfg in enumerate(self.entry.data.get(CONF_ROOMS, [])):
            r_name = cfg.get(CONF_ROOM_NAME, "Unbekannt")
            r_id = f"{_slug(r_name)}_{idx}"
            wins = list(cfg.get(CONF_ROOM_WINDOWS) or [])
            if not wins and cfg.get(CONF_ROOM_WINDOW):
                wins = [cfg[CONF_ROOM_WINDOW]]

            if r_id in saved_rooms:
                room = RoomMLState.from_dict(saved_rooms[r_id])
                room.name = r_name
                room.climate_entity = cfg.get(CONF_ROOM_CLIMATE, "")
                room.powercalc_entity = cfg.get(CONF_ROOM_POWERCALC, "") or ""
                room.window_entity = cfg.get(CONF_ROOM_WINDOW, "") or ""
                room.window_entities = wins
            else:
                base = float(cfg.get(CONF_ROOM_BASELINE, 0.0))
                curr = float(cfg.get(CONF_ROOM_CURRENT, 0.0))
                room = RoomMLState(
                    room_id=r_id,
                    name=r_name,
                    climate_entity=cfg.get(CONF_ROOM_CLIMATE, ""),
                    powercalc_entity=cfg.get(CONF_ROOM_POWERCALC, "") or "",
                    window_entity=cfg.get(CONF_ROOM_WINDOW, "") or "",
                    window_entities=wins,
                    baseline_reading=base,
                    last_booked_reading=curr,
                    pending_reading=curr,
                    last_booking_date=now_iso,
                )
            if not isinstance(room.boiler_off_hours, dict):
                room.boiler_off_hours = {}
            self.rooms[r_id] = room

        if self.rooms and not self.selected_history_room_name:
            self.selected_history_room_name = next(iter(self.rooms.values())).name
        if self.reading_history and not self.selected_history_label:
            self.selected_history_label = self.reading_history[-1].get("label", "")
            self._sync_history_correction_value()

        self._discover_air_sensors()
        self._unsub_state = self.hass.bus.async_listen(
            EVENT_STATE_CHANGED, self._handle_climate_change
        )
        await self._async_save_storage()

    async def _async_save_storage(self) -> None:
        try:
            await self._store.async_save(
                {
                    "rooms": {rid: r.to_dict() for rid, r in self.rooms.items()},
                    "last_reminder_sent": (
                        self._last_reminder_sent.isoformat() if self._last_reminder_sent else None
                    ),
                    "adaptive_weather_enabled": self.adaptive_weather_enabled,
                    "reading_history": self.reading_history,
                    "annual_archives": self.annual_archives,
                    "snoozed_tips": self.snoozed_tips,
                    "current_day_str": self.current_day_str,
                    "current_month_str": self.current_month_str,
                    "daily_units_acc": self.daily_units_acc,
                    "monthly_units_acc": self.monthly_units_acc,
                    "archive_year": self.archive_year,
                    "archive_start_month": self.archive_start_month,
                    "archive_end_month": self.archive_end_month,
                    "archive_units": self.archive_units,
                    "archive_cost_eur": self.archive_cost_eur,
                    "last_auto_rollover_year": self._last_auto_rollover_year,
                }
            )
        except Exception as err:
            _LOGGER.error("Fehler beim Speichern: %s", err)

    def async_shutdown(self) -> None:
        if self._unsub_state:
            self._unsub_state()
            self._unsub_state = None

    async def async_set_adaptive_weather(self, enabled: bool) -> None:
        self.adaptive_weather_enabled = enabled
        self._weather_action_status = "Bereit" if enabled else "Pausiert"
        await self._async_save_storage()
        self.async_set_updated_data(self._build_snapshot())

    async def async_reset_ml_hours(self) -> None:
        now_utc = dt_util.utcnow()
        hours = max(1.0, min(24.0, float(self.rollback_hours)))
        for room in self.rooms.values():
            room.rollback_hours(hours, now_utc)
        self._weather_action_status = f"Letzte {round(hours)}h Lern-Daten verworfen"
        await self._async_save_storage()
        self.async_set_updated_data(self._build_snapshot())

    async def async_reset_ml_all(self) -> None:
        if not self.reset_unlocked:
            self._weather_action_status = "Sicherheitssperre: Erst 'Reset entsperren' einschalten!"
            self.async_set_updated_data(self._build_snapshot())
            return

        for room in self.rooms.values():
            room.reset_ml_learning()
        self.reset_unlocked = False
        self.snoozed_tips.clear()
        self._preheated_triggers.clear()
        self._weather_action_status = "ML-Training sauber zurückgesetzt"
        await self._async_save_storage()
        self.async_set_updated_data(self._build_snapshot())

    async def async_set_archive_year(self, year: int) -> None:
        new_year = max(2000, min(2100, int(year)))
        if new_year != self.archive_year:
            self.archive_year = new_year
            self.archive_room_units.clear()
            self.archive_room_costs.clear()
            self.archive_units = 0.0
            self.archive_cost_eur = 0.0
        self.async_set_updated_data(self._build_snapshot())

    async def async_set_archive_start_month(self, month: int) -> None:
        self.archive_start_month = max(1, min(12, int(month)))
        self.async_set_updated_data(self._build_snapshot())

    async def async_set_archive_end_month(self, month: int) -> None:
        self.archive_end_month = max(1, min(12, int(month)))
        self.async_set_updated_data(self._build_snapshot())

    async def async_set_archive_room_units(self, room_id: str, units: float) -> None:
        self.archive_room_units[room_id] = max(0.0, float(units))
        self.async_set_updated_data(self._build_snapshot())

    async def async_set_archive_room_cost(self, room_id: str, cost: float) -> None:
        self.archive_room_costs[room_id] = max(0.0, float(cost))
        self.async_set_updated_data(self._build_snapshot())

    async def async_select_archive_label(self, label: str) -> None:
        self.selected_archive_label = label
        self.async_set_updated_data(self._build_snapshot())

    async def async_import_archive_year(self) -> None:
        if not self.history_unlock:
            self._weather_action_status = "Sicherheitssperre: Erst 'Historie entsperren' einschalten!"
            self.async_set_updated_data(self._build_snapshot())
            return

        if self.archive_start_month > self.archive_end_month:
            self._weather_action_status = "Start-Monat muss <= End-Monat sein!"
            self.async_set_updated_data(self._build_snapshot())
            return

        # Summiere die eingegebenen Raumwerte
        total_u = sum(self.archive_room_units.values())
        total_c = sum(self.archive_room_costs.values())

        if total_u <= 0.0:
            self._weather_action_status = "Bitte mindestens für einen Raum Einheiten > 0 eingeben!"
            self.async_set_updated_data(self._build_snapshot())
            return

        unit_price = (total_c / total_u) if total_u > 0 else DEFAULT_UNIT_PRICE

        rooms_data = {}
        for rid, room in self.rooms.items():
            u = self.archive_room_units.get(rid, 0.0)
            c = self.archive_room_costs.get(rid, 0.0)
            if u > 0 or c > 0:
                rooms_data[rid] = {
                    "name": room.name,
                    "units": round(u, 1),
                    "cost_eur": round(c, 2)
                }

        self.annual_archives = [
            a for a in self.annual_archives if a.get("year") != self.archive_year
        ]
        self.annual_archives.append(
            {
                "year": self.archive_year,
                "start_month": self.archive_start_month,
                "end_month": self.archive_end_month,
                "timestamp": f"{self.archive_year}-12-31T23:59:59+01:00",
                "total_units": round(total_u, 1),
                "total_cost_eur": round(total_c, 2),
                "unit_price": round(unit_price, 6),
                "manual_import": True,
                "rooms": rooms_data,
            }
        )

        self.history_unlock = False
        sm = MONTH_NAMES[self.archive_start_month - 1]
        em = MONTH_NAMES[self.archive_end_month - 1]
        self._weather_action_status = (
            f"✅ Archiv {self.archive_year} ({sm}-{em}) eingepflegt: "
            f"{total_u:.0f} Einh. / {total_c:.2f} €"
        )
        await self._async_save_storage()
        self.async_set_updated_data(self._build_snapshot())

    async def async_delete_archive_year(self) -> None:
        if not self.history_unlock:
            self._weather_action_status = "Sicherheitssperre: Erst 'Historie entsperren' einschalten!"
            self.async_set_updated_data(self._build_snapshot())
            return

        if not self.selected_archive_label or self.selected_archive_label == "Kein Archiv":
            self._weather_action_status = "Kein Archiv-Eintrag gewählt"
            self.async_set_updated_data(self._build_snapshot())
            return

        try:
            year = int(self.selected_archive_label.split(" ")[0])
        except (ValueError, IndexError):
            self._weather_action_status = "Archiv-Label nicht parsebar"
            self.async_set_updated_data(self._build_snapshot())
            return

        before = len(self.annual_archives)
        self.annual_archives = [a for a in self.annual_archives if a.get("year") != year]
        if len(self.annual_archives) == before:
            self._weather_action_status = f"Archiv {year} nicht gefunden"
        else:
            self.history_unlock = False
            self._weather_action_status = f"🗑️ Archiv {year} gelöscht"
        await self._async_save_storage()
        self.async_set_updated_data(self._build_snapshot())

    async def async_initialize_base_readings(self) -> None:
        if not self.history_unlock:
            self._weather_action_status = "Sicherheitssperre: Erst 'Historie entsperren' einschalten!"
            self.async_set_updated_data(self._build_snapshot())
            return

        now_utc = dt_util.utcnow()
        for room in self.rooms.values():
            val = float(room.pending_reading)
            room.baseline_reading = val
            room.last_booked_reading = val
            room.last_booking_date = now_utc.isoformat()
            room.heating_seconds_since_booking = 0.0
            room.powercalc_kwh_since_booking = 0.0
            room.units_per_heating_hour = 0.0
            room.calibrated_watts = 0.0
            room.powercalc_correction_factor = 1.0
            room.booking_count = 0

        self.reading_history.clear()
        self.selected_history_label = "Noch keine Historie"
        self.history_unlock = False
        self.daily_units_acc = 0.0
        self.monthly_units_acc = 0.0
        self._weather_action_status = "✅ Zählerstände als saubere Basis (Tag 0) initialisiert!"
        await self._async_save_storage()
        self.async_set_updated_data(self._build_snapshot())

    async def async_inject_2024_bill_archive(self) -> None:
        if not self.history_unlock:
            self._weather_action_status = "Sicherheitssperre: Erst 'Historie entsperren' einschalten!"
            self.async_set_updated_data(self._build_snapshot())
            return

        self.annual_archives = [a for a in self.annual_archives if a.get("year") != 2024]
        self.annual_archives.append(
            {
                "year": 2024,
                "start_month": 5,
                "end_month": 12,
                "timestamp": "2024-12-31T23:59:59+01:00",
                "total_units": 3384.0,
                "total_cost_eur": 669.22,
                "unit_price": 0.165715,
                "manual_import": True,
                "rooms": {
                    "flur_0": {"name": "Flur", "units": 1694.0, "cost_eur": 280.72},
                    "esszimmer_3": {"name": "Esszimmer", "units": 1425.0, "cost_eur": 236.14},
                    "badezimmer_unten_1": {"name": "Badezimmer unten", "units": 146.0, "cost_eur": 24.19},
                    "schlafzimmer_2": {"name": "Schlafzimmer", "units": 119.0, "cost_eur": 19.72},
                    "badezimmer_oben_4": {"name": "Badezimmer oben", "units": 0.0, "cost_eur": 0.0},
                },
            }
        )
        self.history_unlock = False
        self._weather_action_status = "✅ Techem-Abrechnung 2024 (Mai-Dez) archiviert!"
        await self._async_save_storage()
        self.async_set_updated_data(self._build_snapshot())

    async def async_annual_rollover(self) -> None:
        if not self.history_unlock:
            self._weather_action_status = "Sicherheitssperre: Erst 'Historie entsperren' einschalten!"
            self.async_set_updated_data(self._build_snapshot())
            return

        now_utc = dt_util.utcnow()
        prev_year = dt_util.as_local(now_utc).year - 1
        unit_price = float(self._opt(CONF_UNIT_PRICE, DEFAULT_UNIT_PRICE))

        tot_units = sum(
            max(0.0, r.last_booked_reading - r.baseline_reading) for r in self.rooms.values()
        )
        tot_cost = round(tot_units * unit_price, 2)

        self.annual_archives = [a for a in self.annual_archives if a.get("year") != prev_year]
        self.annual_archives.append(
            {
                "year": prev_year,
                "start_month": 1,
                "end_month": 12,
                "timestamp": now_utc.isoformat(),
                "total_units": round(tot_units, 1),
                "total_cost_eur": tot_cost,
                "unit_price": unit_price,
                "manual_import": True,
                "rooms": {
                    rid: {
                        "name": r.name,
                        "units": round(max(0.0, r.last_booked_reading - r.baseline_reading), 1),
                        "cost_eur": round(
                            max(0.0, r.last_booked_reading - r.baseline_reading) * unit_price, 2
                        ),
                    }
                    for rid, r in self.rooms.items()
                },
            }
        )

        for room in self.rooms.values():
            room.baseline_reading = 0.0
            room.last_booked_reading = float(room.pending_reading)
            room.heating_seconds_since_booking = 0.0
            room.powercalc_kwh_since_booking = 0.0

        self.history_unlock = False
        self.daily_units_acc = 0.0
        self.monthly_units_acc = 0.0
        self._weather_action_status = (
            f"🎉 Jahreswechsel archiviert (Jahr {prev_year}: {tot_units:.0f} Einh., {tot_cost:.2f} €)"
        )
        await self._async_save_storage()
        self.async_set_updated_data(self._build_snapshot())

    async def _perform_auto_rollover(self, source: str = "auto") -> None:
        local_now = dt_util.as_local(dt_util.utcnow())
        current_year = local_now.year
        unit_price = float(self._opt(CONF_UNIT_PRICE, DEFAULT_UNIT_PRICE))
        prev_year = current_year - 1

        tot_units = sum(
            max(0.0, r.last_booked_reading - r.baseline_reading) for r in self.rooms.values()
        )
        tot_cost = round(tot_units * unit_price, 2)

        self.annual_archives = [a for a in self.annual_archives if a.get("year") != prev_year]
        self.annual_archives.append(
            {
                "year": prev_year,
                "start_month": 1,
                "end_month": 12,
                "timestamp": dt_util.utcnow().isoformat(),
                "total_units": round(tot_units, 1),
                "total_cost_eur": tot_cost,
                "unit_price": unit_price,
                "auto_rollover": True,
                "rooms": {
                    rid: {
                        "name": r.name,
                        "units": round(max(0.0, r.last_booked_reading - r.baseline_reading), 1),
                        "cost_eur": round(
                            max(0.0, r.last_booked_reading - r.baseline_reading) * unit_price, 2
                        ),
                    }
                    for rid, r in self.rooms.items()
                },
            }
        )

        for room in self.rooms.values():
            room.baseline_reading = 0.0
            room.last_booked_reading = float(room.pending_reading)
            room.heating_seconds_since_booking = 0.0
            room.powercalc_kwh_since_booking = 0.0

        self.daily_units_acc = 0.0
        self.monthly_units_acc = 0.0
        self._last_auto_rollover_year = current_year

        tag = "Silvester-Schutz" if source == "auto" else "Auto-Rollover"
        self._weather_action_status = (
            f"🎉 {tag}: Jahr {prev_year} archiviert "
            f"({tot_units:.0f} Einh. / {tot_cost:.2f} €)"
        )
        await self._async_save_storage()

    async def _check_auto_rollover(self) -> None:
        current_year = dt_util.as_local(dt_util.utcnow()).year
        if self._last_auto_rollover_year >= current_year:
            return

        overflow_detected = any(
            r.last_booked_reading > AUTO_ROLLOVER_MIN_OLD
            and r.pending_reading < AUTO_ROLLOVER_MAX_NEW
            for r in self.rooms.values()
        )
        if not overflow_detected:
            return

        await self._perform_auto_rollover(source="auto")

    def _sync_history_correction_value(self) -> None:
        for h in self.reading_history:
            if h.get("label") == self.selected_history_label:
                for r_snap in h.get("rooms", {}).values():
                    if r_snap.get("name") == self.selected_history_room_name:
                        self.history_correction_value = float(r_snap.get("new_reading", 0.0))
                        return

    async def async_select_history_entry(self, label: str) -> None:
        self.selected_history_label = label
        self._sync_history_correction_value()
        self.async_set_updated_data(self._build_snapshot())

    async def async_select_history_room(self, room_name: str) -> None:
        self.selected_history_room_name = room_name
        self._sync_history_correction_value()
        self.async_set_updated_data(self._build_snapshot())

    async def async_apply_history_correction(self) -> None:
        if not self.history_unlock:
            self._weather_action_status = "Sicherheitssperre: Erst 'Historie entsperren' einschalten!"
            self.async_set_updated_data(self._build_snapshot())
            return

        target_entry = next(
            (h for h in self.reading_history if h.get("label") == self.selected_history_label), None
        )
        target_rid = next(
            (rid for rid, r in self.rooms.items() if r.name == self.selected_history_room_name), None
        )
        if not target_entry or not target_rid or target_rid not in target_entry.get("rooms", {}):
            self._weather_action_status = "Historien-Eintrag oder Raum nicht gefunden"
            self.async_set_updated_data(self._build_snapshot())
            return

        target_entry["rooms"][target_rid]["new_reading"] = float(self.history_correction_value)
        self._recalculate_entire_history()
        self.history_unlock = False
        self._sync_history_correction_value()
        self._weather_action_status = f"✅ Historie korrigiert ({self.selected_history_room_name})"
        await self._async_save_storage()
        self.async_set_updated_data(self._build_snapshot())

    async def async_delete_history_entry(self) -> None:
        if not self.history_unlock:
            self._weather_action_status = "Sicherheitssperre: Erst 'Historie entsperren' einschalten!"
            self.async_set_updated_data(self._build_snapshot())
            return

        idx = next(
            (i for i, h in enumerate(self.reading_history) if h.get("label") == self.selected_history_label),
            None,
        )
        if idx is None:
            self._weather_action_status = "Kein Historien-Eintrag gewählt"
            self.async_set_updated_data(self._build_snapshot())
            return

        self.reading_history.pop(idx)
        self._recalculate_entire_history()
        self.history_unlock = False
        self.selected_history_label = self.reading_history[-1].get("label", "") if self.reading_history else ""
        self._sync_history_correction_value()
        self._weather_action_status = "🗑️ Historien-Eintrag gelöscht & neu berechnet"
        await self._async_save_storage()
        self.async_set_updated_data(self._build_snapshot())

    def _recalculate_entire_history(self) -> None:
        kwh_per_unit = float(self._opt(CONF_KWH_PER_UNIT, DEFAULT_KWH_PER_UNIT))
        prev_by_room = {rid: r.baseline_reading for rid, r in self.rooms.items()}

        for idx, h in enumerate(self.reading_history, start=1):
            u_price = float(h.get("unit_price", self._opt(CONF_UNIT_PRICE, DEFAULT_UNIT_PRICE)))
            tot_delta = 0.0
            tot_cost = 0.0
            for rid, r_snap in h.get("rooms", {}).items():
                old_r = prev_by_room.get(rid, 0.0)
                new_r = float(r_snap.get("new_reading", 0.0))

                if new_r < old_r:
                    if new_r < 500 and old_r > 1000:
                        delta = (MAX_TECHEM_COUNTER - old_r) + new_r
                    else:
                        delta = 0.0
                else:
                    delta = new_r - old_r

                cost = round(delta * u_price, 2)
                r_snap["old_reading"] = old_r
                r_snap["delta_units"] = delta
                r_snap["cost_eur"] = cost
                prev_by_room[rid] = new_r
                tot_delta += delta
                tot_cost += cost

            h["total_delta_units"] = round(tot_delta, 1)
            h["total_cost_eur"] = round(tot_cost, 2)
            dt_obj = dt_util.parse_datetime(h.get("timestamp", ""))
            d_str = (
                dt_util.as_local(dt_obj).strftime("%d.%m.%Y %H:%M")
                if dt_obj
                else h.get("timestamp", "")[:16]
            )
            new_lbl = f"#{idx} · {d_str} ({tot_cost:.2f} €)"
            if h.get("label") == self.selected_history_label:
                self.selected_history_label = new_lbl
            h["label"] = new_lbl

        for room in self.rooms.values():
            room.recalibrate_from_history(self.reading_history, kwh_per_unit)

    @callback
    def _handle_climate_change(self, event: Event) -> None:
        if event.context.user_id is None:
            return
        entity_id = event.data.get("entity_id")
        old_st = event.data.get("old_state")
        new_st = event.data.get("new_state")
        if not entity_id or not old_st or not new_st or new_st.state == "off":
            return

        for room in self.rooms.values():
            if room.climate_entity == entity_id:
                try:
                    old_t = float(old_st.attributes.get("temperature"))
                    new_t = float(new_st.attributes.get("temperature"))
                except (TypeError, ValueError):
                    return
                if abs(new_t - old_t) >= 0.4:
                    room.record_manual_feedback(
                        dt_util.now(), old_t, new_t, self._get_outdoor_temp()
                    )
                    self.hass.async_create_task(self._async_save_storage())
                break

    async def async_set_pending_reading(self, room_id: str, value: float) -> None:
        if room_id in self.rooms:
            self.rooms[room_id].pending_reading = float(value)
            await self._async_save_storage()
            self.async_set_updated_data(self._build_snapshot())

    async def async_book_all_readings(self) -> None:
        now_utc = dt_util.utcnow()
        kwh_per_unit = float(self._opt(CONF_KWH_PER_UNIT, DEFAULT_KWH_PER_UNIT))
        unit_price = float(self._opt(CONF_UNIT_PRICE, DEFAULT_UNIT_PRICE))

        current_year = dt_util.as_local(now_utc).year
        overflow_detected = any(
            r.last_booked_reading > AUTO_ROLLOVER_MIN_OLD
            and r.pending_reading < AUTO_ROLLOVER_MAX_NEW
            for r in self.rooms.values()
        )
        if overflow_detected and self._last_auto_rollover_year < current_year:
            await self._perform_auto_rollover(source="book")
            self.async_set_updated_data(self._build_snapshot())
            return

        any_changed = any(
            abs(r.pending_reading - r.last_booked_reading) >= 0.5 for r in self.rooms.values()
        )
        max_hours = 0.0
        for r in self.rooms.values():
            if r.last_booking_date:
                p_dt = dt_util.parse_datetime(r.last_booking_date)
                if p_dt:
                    max_hours = max(max_hours, (now_utc - p_dt).total_seconds() / 3600.0)
        any_runtime = any(r.heating_seconds_since_booking >= 600 for r in self.rooms.values())

        if not any_changed and not (max_hours >= 12.0 and any_runtime):
            self._weather_action_status = "Keine neuen Zählerstände – Doppelklick ignoriert"
            self.async_set_updated_data(self._build_snapshot())
            return

        room_snaps: dict[str, Any] = {}
        tot_delta = 0.0
        tot_cost = 0.0
        for rid, room in self.rooms.items():
            old_r = room.last_booked_reading
            new_r = room.pending_reading

            if new_r < old_r and not (new_r < 500 and old_r > 1000):
                new_r = old_r

            res = room.book_reading(new_r, now_utc, kwh_per_unit, allow_learning_increment=True)
            delta_u = float(res["delta_units"])

            if new_r < old_r:
                if new_r < 500 and old_r > 1000:
                    delta_u = (MAX_TECHEM_COUNTER - old_r) + new_r
                else:
                    delta_u = 0.0

            cost_e = round(delta_u * unit_price, 2)
            tot_delta += delta_u
            tot_cost += cost_e
            room_snaps[rid] = {
                "name": room.name,
                "old_reading": old_r,
                "new_reading": new_r,
                "delta_units": delta_u,
                "cost_eur": cost_e,
                "hours": round(float(res["hours"]), 2),
                "pc_kwh": round(float(res["pc_kwh"]), 2),
                "efficiency": float(res["efficiency"]),
            }

        idx = len(self.reading_history) + 1
        d_str = dt_util.as_local(now_utc).strftime("%d.%m.%Y %H:%M")
        lbl = f"#{idx} · {d_str} ({tot_cost:.2f} €)"
        self.reading_history.append(
            {
                "id": str(idx),
                "timestamp": now_utc.isoformat(),
                "label": lbl,
                "unit_price": unit_price,
                "total_delta_units": round(tot_delta, 1),
                "total_cost_eur": round(tot_cost, 2),
                "rooms": room_snaps,
            }
        )
        self.selected_history_label = lbl
        self._sync_history_correction_value()
        self._weather_action_status = f"Ablesung {lbl} gespeichert & kalibriert"
        await self._async_save_storage()
        self.async_set_updated_data(self._build_snapshot())

    async def async_select_tip(self, label: str) -> None:
        self.selected_tip_label = label
        self.async_set_updated_data(self._build_snapshot())

    def _find_selected_tip(self) -> dict[str, Any] | None:
        if not self._pending_actionable_tips:
            return None
        for t in self._pending_actionable_tips:
            if t.get("label") == self.selected_tip_label:
                return t
        return self._pending_actionable_tips[0]

    async def async_snooze_selected_tip(self) -> None:
        tip = self._find_selected_tip()
        if not tip:
            self._weather_action_status = "Kein Tipp gewählt"
            self.async_set_updated_data(self._build_snapshot())
            return
        until = (dt_util.utcnow() + timedelta(days=14)).isoformat()
        self.snoozed_tips[tip["tip_key"]] = until
        self._weather_action_status = f"14 Tage ausgeblendet: {tip['label']}"
        await self._async_save_storage()
        self.async_set_updated_data(self._build_snapshot())

    async def async_apply_selected_tip(self) -> None:
        tip = self._find_selected_tip()
        if not tip:
            self._weather_action_status = "Kein Tipp gewählt"
            self.async_set_updated_data(self._build_snapshot())
            return

        if not self.hass.services.has_service("scheduler", "edit"):
            self._weather_action_status = "scheduler.edit Dienst fehlt"
            self.async_set_updated_data(self._build_snapshot())
            return

        s_eid = tip["schedule_entity_id"]
        slot_idx = int(tip["slot_index"])
        st = self.hass.states.get(s_eid)
        if not st:
            self._weather_action_status = f"Zeitplan {s_eid} fehlt"
            self.async_set_updated_data(self._build_snapshot())
            return

        attrs = st.attributes
        raw_slots = attrs.get("timeslots") or []
        raw_actions = attrs.get("actions") or []
        entities = [e for e in (attrs.get("entities") or []) if isinstance(e, str)]
        weekdays = list(attrs.get("weekdays") or ["daily"])

        rebuilt_slots: list[dict[str, Any]] = []
        for idx, slot in enumerate(raw_slots):
            if isinstance(slot, str) and " - " in slot:
                start_s, stop_s = slot.split(" - ", 1)
            elif isinstance(slot, dict):
                start_s = str(slot.get("start", "00:00:00"))
                stop_s = str(slot.get("stop", "00:00:00"))
            else:
                continue

            act = raw_actions[idx] if idx < len(raw_actions) and isinstance(raw_actions[idx], dict) else {}
            svc = act.get("service", "climate.set_temperature")
            s_data = dict(act.get("data") or act.get("service_data") or {})
            act_ents = [act["entity_id"]] if act.get("entity_id") else entities
            slot_actions = [
                {"service": svc, "entity_id": ent, "service_data": dict(s_data)} for ent in act_ents
            ]
            rebuilt_slots.append({"start": start_s, "stop": stop_s, "actions": slot_actions})

        if 0 <= slot_idx < len(rebuilt_slots):
            if tip.get("new_temp") is not None:
                for act in rebuilt_slots[slot_idx]["actions"]:
                    act["service_data"]["temperature"] = float(tip["new_temp"])
            if tip.get("new_start") is not None:
                new_start = tip["new_start"]
                rebuilt_slots[slot_idx]["start"] = new_start
                if slot_idx > 0:
                    rebuilt_slots[slot_idx - 1]["stop"] = new_start

        try:
            await self.hass.services.async_call(
                "scheduler", "edit",
                {
                    "entity_id": s_eid,
                    "weekdays": weekdays,
                    "timeslots": rebuilt_slots,
                    "repeat_type": "repeat",
                },
                blocking=True,
            )
            self.snoozed_tips[tip["tip_key"]] = (
                dt_util.utcnow() + timedelta(days=21)
            ).isoformat()
            self._weather_action_status = f"✅ Übernommen: {tip['label']}"
            await self._async_save_storage()
        except Exception as err:
            self._weather_action_status = f"Fehler bei scheduler.edit: {err}"

        self.async_set_updated_data(self._build_snapshot())

    async def _update_weather_forecast(self, now_utc: datetime, fallback_temp: float) -> None:
        if self._last_forecast_fetch and (now_utc - self._last_forecast_fetch).total_seconds() < 900:
            return
        self._last_forecast_fetch = now_utc

        weather_ids = self.hass.states.async_entity_ids("weather")
        if not weather_ids:
            self._forecast_temp = fallback_temp
            self._forecast_summary = f"{fallback_temp:.1f} °C"
            return

        w_ent = "weather.forecast_home" if "weather.forecast_home" in weather_ids else weather_ids[0]
        try:
            resp = await self.hass.services.async_call(
                "weather", "get_forecasts", {"type": "hourly"},
                target={"entity_id": w_ent}, blocking=True, return_response=True,
            )
            fc_list = (resp or {}).get(w_ent, {}).get("forecast", [])
            if fc_list:
                next_3 = fc_list[:3]
                temps = [float(item["temperature"]) for item in next_3 if "temperature" in item]
                conds = [str(item.get("condition", "")) for item in next_3]
                if temps:
                    self._forecast_temp = round(sum(temps) / len(temps), 1)
                    local_h = dt_util.as_local(now_utc).hour
                    self._forecast_sunny = (8 <= local_h <= 16) and any(
                        c in ("sunny", "partlycloudy") for c in conds
                    )
                    cond_txt = "sonnig" if self._forecast_sunny else (conds[0] if conds else "normal")
                    self._forecast_summary = f"{self._forecast_temp:.1f} °C 3h ({cond_txt})"
                    return
        except Exception as err:
            _LOGGER.debug("Wettervorhersage Fehler: %s", err)

        self._forecast_temp = fallback_temp
        self._forecast_summary = f"{fallback_temp:.1f} °C (aktuell)"

    def _get_live_schedules_by_climate(self) -> dict[str, list[dict[str, Any]]]:
        result: dict[str, list[dict[str, Any]]] = {}
        try:
            for s_id in self.hass.states.async_entity_ids("switch"):
                if not s_id.startswith("switch.schedule"):
                    continue
                st = self.hass.states.get(s_id)
                if not st or st.state != "on":
                    continue

                attrs = st.attributes
                target_climates = [
                    e for e in (attrs.get("entities") or [])
                    if isinstance(e, str) and e.startswith("climate.")
                ]
                raw_slots = attrs.get("timeslots") or []
                raw_actions = attrs.get("actions") or []
                if not target_climates:
                    for act in raw_actions:
                        e_id = act.get("entity_id")
                        if e_id and e_id.startswith("climate."):
                            target_climates.append(e_id)

                slots: list[dict[str, Any]] = []
                for idx, slot in enumerate(raw_slots):
                    if isinstance(slot, str) and " - " in slot:
                        p1, p2 = slot.split(" - ", 1)
                        start_s, stop_s = p1[:5], p2[:5]
                    elif isinstance(slot, dict):
                        start_s = str(slot.get("start", "00:00"))[:5]
                        stop_s = str(slot.get("stop", "00:00"))[:5]
                    else:
                        continue

                    t_val: float | None = None
                    if idx < len(raw_actions) and isinstance(raw_actions[idx], dict):
                        act_data = (
                            raw_actions[idx].get("data")
                            or raw_actions[idx].get("service_data")
                            or {}
                        )
                        if "temperature" in act_data:
                            try:
                                t_val = float(act_data["temperature"])
                            except (TypeError, ValueError):
                                pass
                    slots.append({"start": start_s, "stop": stop_s, "temp": t_val})

                nxt_str = "–"
                nxt_raw = attrs.get("next_trigger")
                if nxt_raw:
                    try:
                        nxt_dt = dt_util.parse_datetime(str(nxt_raw))
                        if nxt_dt:
                            nxt_str = dt_util.as_local(nxt_dt).strftime("%a %H:%M")
                    except Exception:
                        pass

                entry = {
                    "entity_id": s_id,
                    "name": attrs.get("friendly_name") or s_id,
                    "weekdays": attrs.get("weekdays") or ["täglich"],
                    "slots": slots,
                    "next_slot": attrs.get("next_slot"),
                    "next_trigger_raw": str(nxt_raw) if nxt_raw else None,
                    "next_trigger_str": nxt_str,
                }
                for c_id in set(target_climates):
                    result.setdefault(c_id, []).append(entry)
        except Exception as err:
            _LOGGER.debug("Scheduler Fehler: %s", err)
        return result

    def _estimate_powercalc_watts(
        self, room: RoomMLState, hvac_mode: str, target_t: float | None,
        indoor_t: float | None, outdoor_t: float,
    ) -> float:
        if room.powercalc_entity:
            pc_st = self.hass.states.get(room.powercalc_entity)
            if pc_st and pc_st.state not in ("unavailable", "unknown", "none"):
                try:
                    return max(0.0, float(pc_st.state))
                except ValueError:
                    pass

        if hvac_mode == "off" or target_t is None or indoor_t is None or target_t <= 10.0:
            return 0.0

        max_w = float(room.nominal_max_watts)
        aussen_faktor = ((20.0 - outdoor_t) / 30.0) * 0.5
        grundlast = max_w * max(0.0, aussen_faktor)
        diff = target_t - indoor_t
        if diff > 0:
            aufheizlast = (diff / 1.5) * max_w
        else:
            aufheizlast = 0.0
            if diff < -0.2:
                grundlast = 0.0
        return round(max(0.0, min(max_w, grundlast + aufheizlast)))

    async def _apply_adaptive_weather_preheat(
        self, live_schedules: dict[str, list[dict[str, Any]]], now_utc: datetime, outdoor_t: float
    ) -> None:
        if not self.adaptive_weather_enabled:
            return

        fc_temp = self._forecast_temp if self._forecast_temp is not None else outdoor_t
        local_hour = dt_util.as_local(now_utc).hour

        for rid, room in self.rooms.items():
            if 4 <= local_hour < 8 and ("ess" in room.name.lower() or "oben" in room.name.lower()):
                continue
            st = self.hass.states.get(room.climate_entity)
            if not st or st.state != "heat":
                continue

            try:
                indoor_t = float(st.attributes.get("current_temperature"))
                cur_target = float(st.attributes.get("temperature"))
            except (TypeError, ValueError):
                continue

            win_ids = room.window_entities or ([room.window_entity] if room.window_entity else [])
            if any(
                (w := self.hass.states.get(wid)) is not None and w.state == "on" for wid in win_ids
            ):
                continue

            for sched in live_schedules.get(room.climate_entity, []):
                nxt_raw = sched.get("next_trigger_raw")
                nxt_slot_idx = sched.get("next_slot")
                slots = sched.get("slots") or []
                if not nxt_raw or nxt_slot_idx is None or nxt_slot_idx >= len(slots):
                    continue
                nxt_dt = dt_util.parse_datetime(nxt_raw)
                if not nxt_dt:
                    continue
                mins_until = (nxt_dt - now_utc).total_seconds() / 60.0
                if not (1.0 <= mins_until <= 45.0):
                    continue
                nxt_temp = slots[nxt_slot_idx].get("temp")
                if nxt_temp is None or (nxt_temp - cur_target) < 1.0 or (nxt_temp - indoor_t) < 0.5:
                    continue

                needed_min = room.predicted_preheat_minutes(
                    indoor_t, nxt_temp, fc_temp, self._forecast_sunny
                )
                if mins_until <= needed_min and self._preheated_triggers.get(rid) != nxt_raw:
                    self._preheated_triggers[rid] = nxt_raw
                    self._weather_action_status = (
                        f"{room.name}: {round(mins_until)}m vorgeheizt auf {nxt_temp}°C"
                    )
                    await self.hass.services.async_call(
                        "climate", "set_temperature",
                        {"entity_id": room.climate_entity, "temperature": nxt_temp},
                        blocking=False,
                    )

    async def _async_update_data(self) -> dict[str, Any]:
        now_utc = dt_util.utcnow()
        local_now = dt_util.as_local(now_utc)
        day_str = local_now.strftime("%Y-%m-%d")
        month_str = local_now.strftime("%Y-%m")
        if day_str != self.current_day_str:
            self.current_day_str = day_str
            self.daily_units_acc = 0.0
        if month_str != self.current_month_str:
            self.current_month_str = month_str
            self.monthly_units_acc = 0.0

        try:
            await self._check_auto_rollover()
        except Exception as err:
            _LOGGER.debug("Auto-rollover check failed: %s", err)

        dt_sec = max(1.0, min(180.0, (now_utc - self._last_tick).total_seconds()))
        self._last_tick = now_utc
        dt_min = dt_sec / 60.0
        outdoor_t = self._get_outdoor_temp()
        cur_hour_str = f"{local_now.hour:02d}"
        kwh_per_unit = float(self._opt(CONF_KWH_PER_UNIT, DEFAULT_KWH_PER_UNIT))

        if not any(r.co2_entity or r.humidity_entity for r in self.rooms.values()):
            self._discover_air_sensors()

        await self._update_weather_forecast(now_utc, outdoor_t)
        live_schedules = self._get_live_schedules_by_climate()

        for room in self.rooms.values():
            try:
                st = self.hass.states.get(room.climate_entity)
                if not st:
                    continue

                try:
                    indoor_t = float(st.attributes.get("current_temperature"))
                except (TypeError, ValueError):
                    indoor_t = None

                try:
                    target_t = float(st.attributes.get("temperature"))
                except (TypeError, ValueError):
                    target_t = None

                pc_watts = self._estimate_powercalc_watts(
                    room, st.state, target_t, indoor_t, outdoor_t
                )

                is_heating = pc_watts > 10.0
                is_heating_up = (
                    st.state == "heat" and indoor_t is not None
                    and target_t is not None and (target_t - indoor_t) > 0.1
                )
                is_cooling_off = (st.state == "off") or (
                    indoor_t is not None and target_t is not None and (target_t - indoor_t) < -0.2
                )

                win_ids = room.window_entities or ([room.window_entity] if room.window_entity else [])
                win_open = any(
                    (w_st := self.hass.states.get(wid)) is not None and w_st.state == "on"
                    for wid in win_ids
                )

                if win_open:
                    room.window_open_minutes += dt_min
                else:
                    room.window_open_minutes = 0.0

                obs_slope: float | None = None
                if indoor_t is not None:
                    if win_open:
                        if room.window_open_start_temp is None:
                            room.window_open_start_temp = indoor_t
                        room.ventilation_seconds_week += dt_sec
                    elif room.window_open_start_temp is not None:
                        room.ventilation_temp_drop_week += max(
                            0.0, room.window_open_start_temp - indoor_t
                        )
                        room.window_open_start_temp = None

                    slope = st.attributes.get("temperature_slope")
                    if slope is None:
                        slope = (st.attributes.get("specific_states") or {}).get("temperature_slope")
                    try:
                        obs_slope = float(slope) if slope is not None else None
                    except (TypeError, ValueError):
                        obs_slope = None

                    if obs_slope is None and room.last_temp is not None and room.last_temp_ts:
                        prev_dt = dt_util.parse_datetime(room.last_temp_ts)
                        if prev_dt and (now_utc - prev_dt).total_seconds() >= 300:
                            obs_slope = (
                                (indoor_t - room.last_temp)
                                / (now_utc - prev_dt).total_seconds()
                            ) * 3600.0
                            room.last_temp = indoor_t
                            room.last_temp_ts = now_utc.isoformat()
                    elif room.last_temp is None:
                        room.last_temp = indoor_t
                        room.last_temp_ts = now_utc.isoformat()

                    if (
                        is_heating_up and not win_open
                        and obs_slope is not None and obs_slope < -0.10
                    ):
                        if target_t is not None and (target_t - indoor_t) >= 0.5:
                            room.boiler_off_streak_min += dt_min
                            room.boiler_off_minutes_week += dt_min
                            if not isinstance(room.boiler_off_hours, dict):
                                room.boiler_off_hours = {}
                            room.boiler_off_hours[cur_hour_str] = (
                                room.boiler_off_hours.get(cur_hour_str, 0) + round(dt_min)
                            )
                            if room.boiler_off_streak_min >= 15.0:
                                room.boiler_currently_off = True
                    else:
                        room.boiler_off_streak_min = 0.0
                        room.boiler_currently_off = False

                    room.train_physics_step(
                        now_utc, indoor_t, outdoor_t, is_heating_up, is_cooling_off,
                        win_open, self._forecast_sunny, obs_slope,
                    )

                if is_heating and not room.boiler_currently_off:
                    dt_kwh = (pc_watts * dt_sec) / 3_600_000.0
                    room.powercalc_kwh_since_booking += dt_kwh
                    room.heating_seconds_since_booking += dt_sec
                    room.heating_seconds_total += dt_sec

                    if room.units_per_heating_hour > 0:
                        inc_units = (dt_sec / 3600.0) * room.units_per_heating_hour
                    else:
                        inc_units = (
                            dt_kwh * room.powercalc_correction_factor
                        ) / max(0.5, kwh_per_unit)
                    self.daily_units_acc += inc_units
                    self.monthly_units_acc += inc_units

                if st.state == "heat" and not win_open and indoor_t is not None and target_t is not None:
                    if (target_t - indoor_t) >= 0.8:
                        room.underheat_minutes_week += dt_min

                room.take_ml_snapshot(now_utc)
            except Exception as err:
                _LOGGER.debug("Fehler Raum-Update %s: %s", room.name, err)

        try:
            await self._apply_adaptive_weather_preheat(live_schedules, now_utc, outdoor_t)
        except Exception as err:
            _LOGGER.debug("Fehler Wetter-Vorsteuerung: %s", err)

        snapshot = self._build_snapshot(live_schedules)
        try:
            await self._check_notifications(snapshot, now_utc)
        except Exception:
            pass
        await self._async_save_storage()
        return snapshot

    async def _check_notifications(self, snapshot: dict[str, Any], now_utc: datetime) -> None:
        notify_svc = str(self._opt(CONF_NOTIFY_SERVICE, DEFAULT_NOTIFY_SERVICE)).strip()
        if not notify_svc:
            return
        svc = notify_svc.removeprefix("notify.")
        if not self.hass.services.has_service("notify", svc):
            return

        if snapshot["reading_due"]:
            if (
                not self._last_reminder_sent
                or (now_utc - self._last_reminder_sent).total_seconds() >= 86400
            ):
                self._last_reminder_sent = now_utc
                await self.hass.services.async_call(
                    "notify", svc,
                    {
                        "title": "Techem Ablesung faellig",
                        "message": (
                            f"Seit {snapshot['days_since_reading']} Tagen keine neuen "
                            "Techem-Staende verbucht."
                        ),
                    },
                    blocking=False,
                )

        for rid, msg in snapshot.get("airing_done_alerts", {}).items():
            last_n = self._last_airing_notify.get(rid)
            if not last_n or (now_utc - last_n).total_seconds() >= 1800:
                self._last_airing_notify[rid] = now_utc
                await self.hass.services.async_call(
                    "notify", svc, {"title": "Fenster schliessen", "message": msg}, blocking=False
                )

    def _build_snapshot(
        self, live_schedules: dict[str, list[dict[str, Any]]] | None = None
    ) -> dict[str, Any]:
        try:
            return self._build_snapshot_internal(live_schedules)
        except Exception as err:
            _LOGGER.error("Schwerwiegender Fehler im Snapshot: %s", err, exc_info=True)
            return {
                "cost_today": 0.0, "cost_month": 0.0, "total_units": 0.0,
                "cost_ytd": 0.0, "balance_ytd": 0.0, "annual_forecast": 0.0,
                "learning_progress": 0, "forecast_accuracy": 0, "days_since_reading": 0,
                "reading_due": False, "airing_needed": False, "airing_done": False,
                "airing_done_alerts": {}, "weather_status": "Fehler im Snapshot",
                "next_tip_summary": "", "tip_options": [], "history_options": [],
                "archive_options": [], "room_options": [],
                "period_overview_markdown": "Fehler bei der Berechnung.",
                "history_markdown": "", "tips_markdown": "", "cost_table": "",
                "ml_table": "", "powercalc_table": "", "ventilation_markdown": "",
                "ml_detail_markdown": "", "efficiency_markdown": "",
                "scheduler_markdown": "", "rooms": {}
            }

    def _build_snapshot_internal(
        self, live_schedules: dict[str, list[dict[str, Any]]] | None = None
    ) -> dict[str, Any]:
        now_utc = dt_util.utcnow()
        local_now = dt_util.as_local(now_utc)
        outdoor_t = self._get_outdoor_temp()
        fc_temp = self._forecast_temp if self._forecast_temp is not None else outdoor_t
        unit_price = float(self._opt(CONF_UNIT_PRICE, DEFAULT_UNIT_PRICE))
        monthly_fixed = float(self._opt(CONF_MONTHLY_FIXED_COST, DEFAULT_MONTHLY_FIXED_COST))
        monthly_prepay = float(self._opt(CONF_MONTHLY_PREPAYMENT, DEFAULT_MONTHLY_PREPAYMENT))
        kwh_per_unit = float(self._opt(CONF_KWH_PER_UNIT, DEFAULT_KWH_PER_UNIT))
        reminder_days = int(self._opt(CONF_REMINDER_DAYS, DEFAULT_REMINDER_DAYS))
        day_of_year = max(1, local_now.timetuple().tm_yday)
        days_in_month = calendar.monthrange(local_now.year, local_now.month)[1]

        if live_schedules is None:
            live_schedules = self._get_live_schedules_by_climate()

        self.snoozed_tips = {
            k: v for k, v in self.snoozed_tips.items()
            if (dt := dt_util.parse_datetime(v)) is not None and dt > now_utc
        }

        total_units_booked = total_live_units = 0.0
        total_progress = total_accuracy = days_since_reading = 0
        all_tips, cost_rows, ml_rows, powercalc_rows = [], [], [], []
        detail_blocks, schedule_blocks, air_rows = [], [], []
        actionable_tips: list[dict[str, Any]] = []
        room_costs_for_rank: list[tuple[float, str, float]] = []
        room_data: dict[str, dict[str, Any]] = {}
        airing_needed = False
        airing_done_alerts: dict[str, str] = {}
        any_actively_heating = False

        for rid, room in self.rooms.items():
            try:
                if room.last_booking_date:
                    last_dt = dt_util.parse_datetime(room.last_booking_date)
                    if last_dt:
                        days_since_reading = max(days_since_reading, (now_utc - last_dt).days)

                st = self.hass.states.get(room.climate_entity)
                try:
                    indoor_t = float(st.attributes.get("current_temperature")) if st else 20.0
                except (TypeError, ValueError):
                    indoor_t = 20.0
                try:
                    target_t = float(st.attributes.get("temperature")) if st else 18.0
                except (TypeError, ValueError):
                    target_t = 18.0

                pc_watts = self._estimate_powercalc_watts(
                    room, st.state if st else "off", target_t, indoor_t, outdoor_t
                )
                if room.boiler_currently_off:
                    r_heat_state = "💤"
                elif pc_watts > 10.0:
                    r_heat_state = "🔥"
                    any_actively_heating = True
                else:
                    r_heat_state = "⏸️"

                win_ids = room.window_entities or ([room.window_entity] if room.window_entity else [])
                win_open = any(
                    (w_st := self.hass.states.get(wid)) is not None and w_st.state == "on"
                    for wid in win_ids
                )

                co2_val: float | None = None
                if room.co2_entity:
                    c_st = self.hass.states.get(room.co2_entity)
                    if c_st and c_st.state not in ("unavailable", "unknown", "none"):
                        try:
                            co2_val = float(c_st.state)
                        except ValueError:
                            pass

                hum_val: float | None = None
                if room.humidity_entity:
                    h_st = self.hass.states.get(room.humidity_entity)
                    if h_st and h_st.state not in ("unavailable", "unknown", "none"):
                        try:
                            hum_val = float(h_st.state)
                        except ValueError:
                            pass

                air_status = "🟢 Frisch"
                if win_open:
                    if co2_val is not None and co2_val <= 650 and room.window_open_minutes >= 3:
                        air_status = "✅ Zu machen!"
                        airing_done_alerts[rid] = (
                            f"{room.name}: CO2 bei {round(co2_val)} ppm – Fenster schließen!"
                        )
                    elif (
                        room.profile == "bathroom" and hum_val is not None
                        and hum_val <= 56 and room.window_open_minutes >= 4
                    ):
                        air_status = "✅ Zu machen!"
                        airing_done_alerts[rid] = (
                            f"{room.name}: Feuchte bei {round(hum_val)}% – Fenster schließen!"
                        )
                    elif room.window_open_minutes >= 12:
                        air_status = "⏰ Zu lange auf!"
                        airing_done_alerts[rid] = (
                            f"{room.name}: Fenster seit {round(room.window_open_minutes)}m offen – schließen!"
                        )
                    else:
                        air_status = f"🪟 Lüftet ({round(room.window_open_minutes)}m)"
                else:
                    if co2_val is not None and co2_val >= 1000:
                        air_status = "💨 Lüften!"
                        airing_needed = True
                    elif room.profile == "bathroom" and hum_val is not None and hum_val >= 68:
                        air_status = "💧 Lüften!"
                        airing_needed = True

                air_rows.append(
                    f"| **{room.name}** | {round(co2_val) if co2_val is not None else '–'} | "
                    f"{f'{round(hum_val)}%' if hum_val is not None else '–'} | {air_status} |"
                )

                if room.last_booked_reading >= room.baseline_reading:
                    yearly_units = room.last_booked_reading - room.baseline_reading
                else:
                    yearly_units = 0.0

                live_hours = room.heating_seconds_since_booking / 3600.0
                if room.units_per_heating_hour > 0:
                    live_est = live_hours * room.units_per_heating_hour
                else:
                    live_est = (
                        room.powercalc_kwh_since_booking * room.powercalc_correction_factor
                    ) / max(0.5, kwh_per_unit)

                room_total_units = yearly_units + live_est
                room_cost_eur = round(room_total_units * unit_price, 2)
                room_costs_for_rank.append((room_cost_eur, room.name, room.last_period_efficiency))

                total_units_booked += yearly_units
                total_live_units += live_est

                prog = room.learning_progress_pct()
                acc = room.forecast_accuracy_pct()
                total_progress += prog
                total_accuracy += acc
                preheat = room.predicted_preheat_minutes(
                    indoor_t, indoor_t + 2.0, fc_temp, self._forecast_sunny
                )
                insul = room.insulation_score()

                pc_cur = f"{room.nominal_max_watts}W"
                pc_target = (
                    f"{round(room.calibrated_watts)}W (×{room.powercalc_correction_factor:.2f})"
                    if room.calibrated_watts > 0
                    else "Lernt"
                )

                room_scheds = live_schedules.get(room.climate_entity, [])
                r_tips, r_sched_lines, r_actions = room.generate_tips(
                    indoor_t, fc_temp, room_scheds, self._forecast_sunny
                )
                for act in r_actions:
                    if act.get("tip_key") not in self.snoozed_tips:
                        actionable_tips.append(act)
                for t in r_tips:
                    if not any(
                        a.get("description") == t and a.get("tip_key") in self.snoozed_tips
                        for a in r_actions
                    ):
                        all_tips.append(t)
                if r_sched_lines:
                    schedule_blocks.extend(r_sched_lines)

                detail_blocks.append(
                    room.detail_report(indoor_t, fc_temp, unit_price, self._forecast_sunny)
                )

                min_t = f"{room.learned_min_temp:.1f}" if room.learned_min_temp is not None else "–"
                max_t = f"{room.learned_max_temp:.1f}" if room.learned_max_temp is not None else "–"

                cost_rows.append(
                    f"| {r_heat_state} **{room.name}** | {round(room_total_units)} | "
                    f"{room_cost_eur:.2f} € | {live_hours:.1f}h |"
                )
                ml_rows.append(
                    f"| **{room.name}** | {prog}% ({acc}%) | {insul} | {preheat}m | {min_t}/{max_t} |"
                )
                powercalc_rows.append(
                    f"| **{room.name}** | {pc_cur} | **{pc_target}** | "
                    f"{room.powercalc_kwh_since_booking:.1f} kWh |"
                )

                room_data[rid] = {
                    "name": room.name,
                    "profile": room.profile,
                    "pending_reading": room.pending_reading,
                    "last_booked": room.last_booked_reading,
                    "yearly_units": round(room_total_units, 1),
                    "yearly_kwh": round(room_total_units * kwh_per_unit, 1),
                    "cost_eur": room_cost_eur,
                    "heating_hours_week": round(live_hours, 2),
                    "learning_pct": prog,
                    "accuracy_pct": acc,
                    "insulation_score": insul,
                    "preheat_min": preheat,
                    "calibrated_watts": round(room.calibrated_watts),
                    "units_per_hour": round(room.units_per_heating_hour, 3),
                    "heat_rate": round(room.predicted_heat_rate(indoor_t, fc_temp), 2),
                    "cool_rate": round(
                        room.predicted_cool_rate(indoor_t, fc_temp, self._forecast_sunny), 2
                    ),
                    "anomaly": room.anomaly_warning,
                }
            except Exception as err:
                _LOGGER.debug("Fehler Raum-Snapshot %s: %s", room.name, err)

        self._pending_actionable_tips = actionable_tips
        tip_labels = [t.get("label", "") for t in actionable_tips if t.get("label")]
        if tip_labels and self.selected_tip_label not in tip_labels:
            self.selected_tip_label = tip_labels[0]
        elif not tip_labels:
            self.selected_tip_label = "Keine offenen Tipps"

        history_labels = [h.get("label", "") for h in reversed(self.reading_history) if h.get("label")]
        if history_labels and self.selected_history_label not in history_labels:
            self.selected_history_label = history_labels[0]
            self._sync_history_correction_value()
        elif not history_labels:
            self.selected_history_label = "Noch keine Historie"

        archive_labels = [
            f"{arc.get('year', 0)} ({self._format_period(arc)})"
            for arc in sorted(self.annual_archives, key=lambda a: a.get("year", 0), reverse=True)
        ]
        if archive_labels and self.selected_archive_label not in archive_labels:
            self.selected_archive_label = archive_labels[0]
        elif not archive_labels:
            self.selected_archive_label = "Kein Archiv"

        num_rooms = max(1, len(self.rooms))
        avg_progress = round(total_progress / num_rooms)
        avg_accuracy = round(total_accuracy / num_rooms)
        total_units = total_units_booked + total_live_units

        m_idx = local_now.month - 1
        fixed_today = monthly_fixed / days_in_month
        fixed_month = monthly_fixed * (local_now.day / days_in_month)
        fixed_ytd = monthly_fixed * (day_of_year / 30.4375)
        prepaid_ytd = monthly_prepay * (day_of_year / 30.4375)

        cost_today = round((self.daily_units_acc * unit_price) + fixed_today, 2)
        cost_month = round((self.monthly_units_acc * unit_price) + fixed_month, 2)
        cost_ytd = round((total_units * unit_price) + fixed_ytd, 2)
        balance_ytd = round(prepaid_ytd - cost_ytd, 2)

        vdi_passed = (
            sum(VDI_MONTHLY_WEIGHTS[:m_idx])
            + (VDI_MONTHLY_WEIGHTS[m_idx] * (local_now.day / days_in_month))
        )
        vdi_passed = max(10.0, vdi_passed)
        if total_units > 0:
            annual_consumption_est = (total_units * unit_price) * (1000.0 / vdi_passed)
        else:
            month_proj_units = (self.monthly_units_acc / max(1, local_now.day)) * days_in_month
            annual_consumption_est = (
                (month_proj_units * unit_price)
                * (1000.0 / max(13.0, VDI_MONTHLY_WEIGHTS[m_idx]))
            )
        annual_forecast = round(annual_consumption_est + (12.0 * monthly_fixed), 2)

        real_bookings = len(self.reading_history)
        calib_source = (
            f"Kalibriert ({real_bookings} Ablesung)" if real_bookings > 0 else "Powercalc-Schätzung"
        )
        heat_state_txt = "🔥 Aktiv" if any_actively_heating else "⏸️ Alle aus / Spar"

        archive_comparison_lines = []
        if self.annual_archives:
            try:
                sorted_arcs = sorted(self.annual_archives, key=lambda a: a.get("year", 0))
                latest_arc = sorted_arcs[-1]
                arc_year = latest_arc.get("year", 0)
                arc_units = float(latest_arc.get("total_units", 0.0))
                arc_cost = float(latest_arc.get("total_cost_eur", 0.0))
                arc_unit_price = float(latest_arc.get("unit_price", unit_price))
                arc_sm = int(latest_arc.get("start_month", 1))
                arc_em = int(latest_arc.get("end_month", 12))

                vdi_arc_covered = sum(VDI_MONTHLY_WEIGHTS[arc_sm - 1:arc_em])
                vdi_arc_covered = max(10.0, vdi_arc_covered)
                arc_annual_units = arc_units * 1000.0 / vdi_arc_covered
                arc_annual_cost = round(arc_annual_units * arc_unit_price + 12.0 * monthly_fixed, 2)

                diff_cost = annual_forecast - arc_annual_cost
                diff_pct = ((annual_forecast / max(1.0, arc_annual_cost)) - 1.0) * 100.0
                sign = "+" if diff_cost > 0 else ""
                comp_icon = "📈" if diff_cost > 0 else "📉"

                period_note = ""
                if arc_sm > 1 or arc_em < 12:
                    months_count = arc_em - arc_sm + 1
                    period_note = (
                        f" *(Teiljahr {MONTH_NAMES[arc_sm - 1]}-{MONTH_NAMES[arc_em - 1]}, "
                        f"{months_count} Mon.)*"
                    )

                archive_comparison_lines.append(
                    f"\n**Vergleich mit Abrechnung {arc_year}**: "
                    f"{arc_units:.0f} Einh. / {arc_cost:.2f} €{period_note}\n"
                    f"→ Auf Jahr hochgerechnet (VDI 2067): **{arc_annual_units:.0f} Einh.** / "
                    f"**{arc_annual_cost:.2f} €**\n"
                    f"{comp_icon} Jahresprognose liegt bei **{sign}{diff_cost:.2f} € "
                    f"({sign}{diff_pct:.1f} %)** im Vergleich zum Vorjahr."
                )
            except Exception as err:
                _LOGGER.debug("Fehler bei Archivvergleich: %s", err)
                archive_comparison_lines.append("\n*(Archiv-Vergleich aktuell fehlerhaft)*")

        period_md = (
            "| Zeitraum | Verbrauch | Fixkosten | Gesamt |\n"
            "| :--- | :---: | :---: | :---: |\n"
            f"| **Heute** | {self.daily_units_acc:.1f} Einh. "
            f"({self.daily_units_acc * unit_price:.2f} €) | {fixed_today:.2f} € | "
            f"**{cost_today:.2f} €** |\n"
            f"| **Monat** | {self.monthly_units_acc:.1f} Einh. "
            f"({self.monthly_units_acc * unit_price:.2f} €) | {fixed_month:.2f} € | "
            f"**{cost_month:.2f} €** |\n"
            f"| **Jahr bisher** | {total_units:.0f} Einh. "
            f"({total_units * unit_price:.2f} €) | {fixed_ytd:.2f} € | "
            f"**{cost_ytd:.2f} €** |\n"
            f"| **VDI-Jahresprognose** | – | {12 * monthly_fixed:.0f} € | "
            f"**{annual_forecast:.2f} €** |\n\n"
            f"Datenbasis: `{calib_source}` · Heizbetrieb: `{heat_state_txt}`"
            + "".join(archive_comparison_lines)
        )

        total_consumption_eur = max(0.01, sum(c for c, _, _ in room_costs_for_rank))
        eff_rows = [
            "| Raum | Anteil | Spar (-1°C/Mon) | Effizienz |",
            "| :--- | :---: | :---: | :---: |",
        ]
        effective_days = max(30, day_of_year)
        for r_eur, r_name, r_eff in sorted(room_costs_for_rank, reverse=True):
            share = round((r_eur / total_consumption_eur) * 100)
            save_1c = round(((r_eur / effective_days) * 30.4375) * 0.07, 2)
            eff_txt = f"{r_eff:.2f}" if r_eff is not None and r_eff > 0 else "–"
            eff_rows.append(f"| **{r_name}** | {share}% | ~{save_1c:.2f} € | {eff_txt} |")

        archive_sections = []
        if self.annual_archives:
            archive_sections.append("### 📁 Archivierte Vorjahre")
            for arc in sorted(
                self.annual_archives, key=lambda a: a.get("year", 0), reverse=True
            ):
                period = self._format_period(arc)
                tag = ""
                if arc.get("auto_rollover"):
                    tag = " _(auto)_"
                elif arc.get("manual_import"):
                    tag = " _(manuell)_"

                r_txt = ""
                if arc.get("rooms"):
                    r_txt = "\n- " + " · ".join(
                        f"{ra.get('name', '?')}: {ra.get('units', 0):.0f} ({ra.get('cost_eur', 0):.2f} €)"
                        for ra in arc["rooms"].values()
                    )

                archive_sections.append(
                    f"**Jahr {arc.get('year', 0)}** ({period}){tag}: "
                    f"`{arc.get('total_units', 0):.0f} Einheiten` · **`{arc.get('total_cost_eur', 0):.2f} €`**{r_txt}"
                )

        if self.reading_history:
            hist_rows = [
                "| Nr. & Datum | Einh. | Kosten | Details pro Raum |",
                "| :--- | :---: | :---: | :--- |",
            ]
            for h in reversed(self.reading_history[-15:]):
                r_parts = [
                    f"{rs.get('name', '?')}: {rs.get('old_reading', 0):.0f}→{rs.get('new_reading', 0):.0f} "
                    f"(+{rs.get('delta_units', 0):.0f})"
                    for rs in h.get("rooms", {}).values()
                ]
                hist_rows.append(
                    f"| **{h.get('label', '')}** | +{h.get('total_delta_units', 0):.0f} | "
                    f"**{h.get('total_cost_eur', 0):.2f} €** | "
                    + " · ".join(r_parts) + " |"
                )
            history_md = "\n".join(hist_rows)
            if archive_sections:
                history_md += "\n\n" + "\n\n".join(archive_sections)
        else:
            history_md = (
                "Noch keine laufenden Verbuchungen vorhanden. Nutze unten "
                "**Stände als Basis initialisieren**, um Tag 0 sauber zu starten."
            )
            if archive_sections:
                history_md += "\n\n" + "\n\n".join(archive_sections)

        cost_table = (
            "| Raum | Einh. | Kosten | Aktiv |\n| :--- | :---: | :---: | :---: |\n"
            + "\n".join(cost_rows)
        )
        ml_table = (
            "| Raum | Lern (Treffer) | Dämm | +2°C | Min/Max |\n"
            "| :--- | :---: | :---: | :---: | :---: |\n" + "\n".join(ml_rows)
        )
        pc_table = (
            "| Raum | max_watt | Empfehlung | PC kWh |\n| :--- | :---: | :---: | :---: |\n"
            + "\n".join(powercalc_rows)
        )
        vent_table = (
            "| Raum | CO₂ | Feuchte | Status |\n| :--- | :---: | :---: | :--- |\n"
            + "\n".join(air_rows)
        )

        if not all_tips:
            all_tips = [
                "🟢 Noch keine statistisch sicheren Abweichungen erkannt "
                "(Tipps erscheinen erst bei hoher Modell-Sicherheit)."
            ]

        sched_md = (
            "\n\n---\n\n".join(schedule_blocks)
            if schedule_blocks
            else "Keine aktiven Scheduler-Pläne gefunden."
        )
        next_tip_summary = (
            f"{len(actionable_tips)} qualifizierte(r) Tipp(s)"
            if actionable_tips
            else "Kein offener Tipp"
        )

        return {
            "cost_today": cost_today,
            "cost_month": cost_month,
            "total_units": round(total_units, 1),
            "cost_ytd": cost_ytd,
            "balance_ytd": balance_ytd,
            "annual_forecast": annual_forecast,
            "learning_progress": avg_progress,
            "forecast_accuracy": avg_accuracy,
            "days_since_reading": days_since_reading,
            "reading_due": days_since_reading >= reminder_days,
            "airing_needed": airing_needed,
            "airing_done": len(airing_done_alerts) > 0,
            "airing_done_alerts": airing_done_alerts,
            "weather_status": f"{self._forecast_summary} · {self._weather_action_status}",
            "next_tip_summary": next_tip_summary,
            "tip_options": tip_labels or ["Keine offenen Tipps"],
            "history_options": history_labels or ["Noch keine Historie"],
            "archive_options": archive_labels or ["Kein Archiv"],
            "room_options": [r.name for r in self.rooms.values()],
            "period_overview_markdown": period_md,
            "history_markdown": history_md,
            "tips_markdown": "\n\n".join(all_tips),
            "cost_table": cost_table,
            "ml_table": ml_table,
            "powercalc_table": pc_table,
            "ventilation_markdown": vent_table,
            "ml_detail_markdown": "\n\n---\n\n".join(detail_blocks),
            "efficiency_markdown": "\n".join(eff_rows),
            "scheduler_markdown": sched_md,
            "rooms": room_data,
        }
