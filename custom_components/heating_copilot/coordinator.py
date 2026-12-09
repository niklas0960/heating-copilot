"""Coordinator v2.1: Adaptive Daily/Monthly/VDI-Annual Costs, Boiler-Off Pause & Deletable History."""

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
    STORAGE_KEY,
    STORAGE_VERSION,
    VDI_MONTHLY_WEIGHTS,
)
from .ml_engine import RoomMLState

_LOGGER = logging.getLogger(__name__)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "room"


class HeatingCopilotCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Manage local ML, adaptive daily/monthly/VDI costs, editable history & weather preheat."""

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
        self.selected_history_label: str = ""
        self.selected_history_room_name: str = ""
        self.history_correction_value: float = 0.0
        self.history_unlock: bool = False

        # Daily / Monthly adaptive consumption accumulators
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
                dc = (st.attributes.get("device_class") if st else None) or entry.device_class or entry.original_device_class
                if dc == "carbon_dioxide" and not room.co2_entity:
                    room.co2_entity = entry.entity_id
                elif dc == "humidity" and not room.humidity_entity:
                    room.humidity_entity = entry.entity_id

    async def async_initialize(self) -> None:
        stored = await self._store.async_load()
        saved_rooms: dict[str, Any] = {}
        if isinstance(stored, dict):
            saved_rooms = stored.get("rooms", {})
            rem_iso = stored.get("last_reminder_sent")
            if rem_iso:
                self._last_reminder_sent = dt_util.parse_datetime(rem_iso)
            self.adaptive_weather_enabled = bool(stored.get("adaptive_weather_enabled", True))
            self.reading_history = list(stored.get("reading_history", []))
            self.snoozed_tips = dict(stored.get("snoozed_tips", {}))
            self.current_day_str = str(stored.get("current_day_str", self.current_day_str))
            self.current_month_str = str(stored.get("current_month_str", self.current_month_str))
            self.daily_units_acc = float(stored.get("daily_units_acc", 0.0))
            self.monthly_units_acc = float(stored.get("monthly_units_acc", 0.0))

        now_iso = dt_util.utcnow().isoformat()
        for idx, cfg in enumerate(self.entry.data.get(CONF_ROOMS, [])):
            r_name = cfg[CONF_ROOM_NAME]
            r_id = f"{_slug(r_name)}_{idx}"
            wins = list(cfg.get(CONF_ROOM_WINDOWS) or [])
            if not wins and cfg.get(CONF_ROOM_WINDOW):
                wins = [cfg[CONF_ROOM_WINDOW]]

            if r_id in saved_rooms:
                room = RoomMLState.from_dict(saved_rooms[r_id])
                room.name = r_name
                room.climate_entity = cfg[CONF_ROOM_CLIMATE]
                room.powercalc_entity = cfg.get(CONF_ROOM_POWERCALC, "") or ""
                room.window_entity = cfg.get(CONF_ROOM_WINDOW, "") or ""
                room.window_entities = wins
            else:
                base = float(cfg.get(CONF_ROOM_BASELINE, 0.0))
                curr = float(cfg.get(CONF_ROOM_CURRENT, 0.0))
                room = RoomMLState(
                    room_id=r_id,
                    name=r_name,
                    climate_entity=cfg[CONF_ROOM_CLIMATE],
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

        # Expose legacy pre-v2.0 bookings in history so user can inspect & delete them cleanly
        if not self.reading_history and any(r.booking_count > 0 for r in self.rooms.values()):
            self.reading_history.append(
                {
                    "id": "0",
                    "is_legacy": True,
                    "timestamp": now_iso,
                    "label": "#0 · Alt-Testbuchungen (vor Historie)",
                    "unit_price": float(self._opt(CONF_UNIT_PRICE, DEFAULT_UNIT_PRICE)),
                    "total_delta_units": 0.0,
                    "total_cost_eur": 0.0,
                    "rooms": {
                        rid: {
                            "name": r.name,
                            "old_reading": r.last_booked_reading,
                            "new_reading": r.last_booked_reading,
                            "delta_units": 0.0,
                            "cost_eur": 0.0,
                            "hours": 0.0,
                            "pc_kwh": 0.0,
                            "efficiency": 0.0,
                        }
                        for rid, r in self.rooms.items()
                    },
                }
            )

        if self.rooms and not self.selected_history_room_name:
            self.selected_history_room_name = next(iter(self.rooms.values())).name
        if self.reading_history and not self.selected_history_label:
            self.selected_history_label = self.reading_history[-1]["label"]
            self._sync_history_correction_value()

        self._discover_air_sensors()
        self._unsub_state = self.hass.bus.async_listen(
            EVENT_STATE_CHANGED, self._handle_climate_change
        )
        await self._async_save_storage()

    async def _async_save_storage(self) -> None:
        await self._store.async_save(
            {
                "rooms": {rid: r.to_dict() for rid, r in self.rooms.items()},
                "last_reminder_sent": (
                    self._last_reminder_sent.isoformat() if self._last_reminder_sent else None
                ),
                "adaptive_weather_enabled": self.adaptive_weather_enabled,
                "reading_history": self.reading_history,
                "snoozed_tips": self.snoozed_tips,
                "current_day_str": self.current_day_str,
                "current_month_str": self.current_month_str,
                "daily_units_acc": self.daily_units_acc,
                "monthly_units_acc": self.monthly_units_acc,
            }
        )

    def async_shutdown(self) -> None:
        if self._unsub_state:
            self._unsub_state()
            self._unsub_state = None

    async def async_set_adaptive_weather(self, enabled: bool) -> None:
        self.adaptive_weather_enabled = enabled
        self._weather_action_status = "Bereit (Überwacht Zeitpläne)" if enabled else "Pausiert (Schalter aus)"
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

    # ---------------- Editable & Deletable History ----------------

    def _sync_history_correction_value(self) -> None:
        for h in self.reading_history:
            if h["label"] == self.selected_history_label:
                for r_snap in h.get("rooms", {}).values():
                    if r_snap["name"] == self.selected_history_room_name:
                        self.history_correction_value = float(r_snap["new_reading"])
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
            (h for h in self.reading_history if h["label"] == self.selected_history_label), None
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
        """Delete the selected reading entry (protected by history_unlock)."""
        if not self.history_unlock:
            self._weather_action_status = "Sicherheitssperre: Erst 'Historie entsperren' einschalten!"
            self.async_set_updated_data(self._build_snapshot())
            return

        idx = next(
            (i for i, h in enumerate(self.reading_history) if h["label"] == self.selected_history_label),
            None,
        )
        if idx is None:
            self._weather_action_status = "Kein Historien-Eintrag gewählt"
            self.async_set_updated_data(self._build_snapshot())
            return

        removed = self.reading_history.pop(idx)
        if removed.get("is_legacy"):
            # Clear legacy counter without wiping current meter readings
            for room in self.rooms.values():
                room.booking_count = 0
                room.units_per_heating_hour = 0.0
                room.calibrated_watts = 0.0
                room.powercalc_correction_factor = 1.0
        else:
            self._recalculate_entire_history()

        self.history_unlock = False
        self.selected_history_label = self.reading_history[-1]["label"] if self.reading_history else ""
        self._sync_history_correction_value()
        self._weather_action_status = f"🗑️ Eintrag gelöscht & alles neu berechnet"
        await self._async_save_storage()
        self.async_set_updated_data(self._build_snapshot())

    def _recalculate_entire_history(self) -> None:
        kwh_per_unit = float(self._opt(CONF_KWH_PER_UNIT, DEFAULT_KWH_PER_UNIT))
        prev_by_room = {rid: r.baseline_reading for rid, r in self.rooms.items()}
        real_entries = [h for h in self.reading_history if not h.get("is_legacy")]

        for idx, h in enumerate(real_entries, start=1):
            u_price = float(h.get("unit_price", self._opt(CONF_UNIT_PRICE, DEFAULT_UNIT_PRICE)))
            tot_delta = 0.0
            tot_cost = 0.0
            for rid, r_snap in h.get("rooms", {}).items():
                old_r = prev_by_room.get(rid, 0.0)
                new_r = float(r_snap["new_reading"])
                delta = new_r if new_r < old_r else (new_r - old_r)
                cost = round(delta * u_price, 2)
                r_snap["old_reading"] = old_r
                r_snap["delta_units"] = delta
                r_snap["cost_eur"] = cost
                prev_by_room[rid] = new_r
                tot_delta += delta
                tot_cost += cost

            h["total_delta_units"] = round(tot_delta, 1)
            h["total_cost_eur"] = round(tot_cost, 2)
            dt_obj = dt_util.parse_datetime(h["timestamp"])
            d_str = dt_util.as_local(dt_obj).strftime("%d.%m.%Y %H:%M") if dt_obj else h["timestamp"][:16]
            new_lbl = f"#{idx} · {d_str} ({tot_cost:.2f} €)"
            if h["label"] == self.selected_history_label:
                self.selected_history_label = new_lbl
            h["label"] = new_lbl

        for room in self.rooms.values():
            room.recalibrate_from_history(real_entries, kwh_per_unit)

    # ---------------- Climate & Booking ----------------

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

        any_changed = any(
            abs(r.pending_reading - r.last_booked_reading) >= 0.5 for r in self.rooms.values()
        )
        max_hours = 0.0
        for r in self.rooms.values():
            if r.last_booking_date:
                p_dt = dt_util.parse_datetime(r.last_booking_date)
                if p_dt:
                    max_hours = max(max_hours, (now_utc - p_dt).total_seconds() / 3600.0)
        any_runtime = any(r.heating_seconds_since_booking >= 1800 for r in self.rooms.values())

        if not any_changed and not (max_hours >= 12.0 and any_runtime):
            self._weather_action_status = "Keine neuen Zählerstände – Doppelklick ignoriert"
            self.async_set_updated_data(self._build_snapshot())
            return

        # Remove synthetic legacy marker once first real reading is booked
        self.reading_history = [h for h in self.reading_history if not h.get("is_legacy")]

        room_snaps: dict[str, Any] = {}
        tot_delta = 0.0
        tot_cost = 0.0
        for rid, room in self.rooms.items():
            old_r = room.last_booked_reading
            new_r = room.pending_reading
            res = room.book_reading(new_r, now_utc, kwh_per_unit, allow_learning_increment=True)
            delta_u = float(res["delta_units"])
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

    # ---------------- Selective Tip Actions & Snooze ----------------

    async def async_select_tip(self, label: str) -> None:
        self.selected_tip_label = label
        self.async_set_updated_data(self._build_snapshot())

    def _find_selected_tip(self) -> dict[str, Any] | None:
        if not self._pending_actionable_tips:
            return None
        for t in self._pending_actionable_tips:
            if t["label"] == self.selected_tip_label:
                return t
        return self._pending_actionable_tips[0]

    async def async_snooze_selected_tip(self) -> None:
        tip = self._find_selected_tip()
        if not tip:
            self._weather_action_status = "Kein Tipp zum Ausblenden gewählt"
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
            self._weather_action_status = "Kein anwendbarer Tipp gewählt"
            self.async_set_updated_data(self._build_snapshot())
            return

        if not self.hass.services.has_service("scheduler", "edit"):
            self._weather_action_status = "Dienst scheduler.edit nicht gefunden"
            self.async_set_updated_data(self._build_snapshot())
            return

        s_eid = tip["schedule_entity_id"]
        slot_idx = int(tip["slot_index"])
        st = self.hass.states.get(s_eid)
        if not st:
            self._weather_action_status = f"Zeitplan {s_eid} nicht gefunden"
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
            slot_actions = [{"service": svc, "entity_id": ent, "service_data": dict(s_data)} for ent in act_ents]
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
                {"entity_id": s_eid, "weekdays": weekdays, "timeslots": rebuilt_slots, "repeat_type": "repeat"},
                blocking=True,
            )
            self.snoozed_tips[tip["tip_key"]] = (dt_util.utcnow() + timedelta(days=21)).isoformat()
            self._weather_action_status = f"✅ Übernommen: {tip['label']}"
            await self._async_save_storage()
        except Exception as err:  # noqa: BLE001
            self._weather_action_status = f"Fehler bei scheduler.edit: {err}"

        self.async_set_updated_data(self._build_snapshot())

    # ---------------- Weather & Schedules ----------------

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
                    self._forecast_sunny = (8 <= local_h <= 16) and any(c in ("sunny", "partlycloudy") for c in conds)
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
                    e for e in (attrs.get("entities") or []) if isinstance(e, str) and e.startswith("climate.")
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
                        act_data = raw_actions[idx].get("data") or raw_actions[idx].get("service_data") or {}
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
        self, room: RoomMLState, hvac_mode: str, target_t: float | None, indoor_t: float | None, outdoor_t: float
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
            if any((w := self.hass.states.get(wid)) is not None and w.state == "on" for wid in win_ids):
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

                needed_min = room.predicted_preheat_minutes(indoor_t, nxt_temp, fc_temp, self._forecast_sunny)
                if mins_until <= needed_min and self._preheated_triggers.get(rid) != nxt_raw:
                    self._preheated_triggers[rid] = nxt_raw
                    self._weather_action_status = f"{room.name}: {round(mins_until)}m vorgeheizt auf {nxt_temp}°C"
                    await self.hass.services.async_call(
                        "climate", "set_temperature",
                        {"entity_id": room.climate_entity, "temperature": nxt_temp}, blocking=False,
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

                pc_watts = self._estimate_powercalc_watts(room, st.state, target_t, indoor_t, outdoor_t)

                is_heating = pc_watts > 10.0
                is_heating_up = (
                    st.state == "heat" and indoor_t is not None and target_t is not None and (target_t - indoor_t) > 0.1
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
                        room.ventilation_temp_drop_week += max(0.0, room.window_open_start_temp - indoor_t)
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
                            obs_slope = ((indoor_t - room.last_temp) / (now_utc - prev_dt).total_seconds()) * 3600.0
                            room.last_temp = indoor_t
                            room.last_temp_ts = now_utc.isoformat()
                    elif room.last_temp is None:
                        room.last_temp = indoor_t
                        room.last_temp_ts = now_utc.isoformat()

                    # Detect dead boiler / stopped heating (cooling despite heat demand)
                    if is_heating_up and not win_open and obs_slope is not None and obs_slope < -0.10:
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

                # Stop counting units/kWh whenever thermostat is off OR central boiler is asleep
                if is_heating and not room.boiler_currently_off:
                    dt_kwh = (pc_watts * dt_sec) / 3_600_000.0
                    room.powercalc_kwh_since_booking += dt_kwh
                    room.heating_seconds_since_booking += dt_sec
                    room.heating_seconds_total += dt_sec

                    # Adaptive live unit estimate: use calibrated rate once available, else Powercalc kWh
                    if room.units_per_heating_hour > 0:
                        inc_units = (dt_sec / 3600.0) * room.units_per_heating_hour
                    else:
                        inc_units = (dt_kwh * room.powercalc_correction_factor) / max(0.5, kwh_per_unit)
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
            if not self._last_reminder_sent or (now_utc - self._last_reminder_sent).total_seconds() >= 86400:
                self._last_reminder_sent = now_utc
                await self.hass.services.async_call(
                    "notify", svc,
                    {
                        "title": "Techem Ablesung faellig",
                        "message": f"Seit {snapshot['days_since_reading']} Tagen keine neuen Techem-Staende verbucht.",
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

    def _build_snapshot(self, live_schedules: dict[str, list[dict[str, Any]]] | None = None) -> dict[str, Any]:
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
        all_tips, cost_rows, ml_rows, powercalc_rows, detail_blocks, schedule_blocks, air_rows = [], [], [], [], [], [], []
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

                pc_watts = self._estimate_powercalc_watts(room, st.state if st else "off", target_t, indoor_t, outdoor_t)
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
                        airing_done_alerts[rid] = f"{room.name}: CO2 bei {round(co2_val)} ppm – Fenster schließen!"
                    elif room.profile == "bathroom" and hum_val is not None and hum_val <= 56 and room.window_open_minutes >= 4:
                        air_status = "✅ Zu machen!"
                        airing_done_alerts[rid] = f"{room.name}: Feuchte bei {round(hum_val)}% – Fenster schließen!"
                    elif room.window_open_minutes >= 12:
                        air_status = "⏰ Zu lange auf!"
                        airing_done_alerts[rid] = f"{room.name}: Fenster seit {round(room.window_open_minutes)}m offen – schließen!"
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

                yearly_units = (
                    room.last_booked_reading - room.baseline_reading
                    if room.last_booked_reading >= room.baseline_reading
                    else room.last_booked_reading
                )
                live_hours = room.heating_seconds_since_booking / 3600.0
                if room.units_per_heating_hour > 0:
                    live_est = live_hours * room.units_per_heating_hour
                else:
                    live_est = (room.powercalc_kwh_since_booking * room.powercalc_correction_factor) / max(0.5, kwh_per_unit)

                room_total_units = yearly_units + live_est
                room_cost_eur = round(room_total_units * unit_price, 2)
                room_costs_for_rank.append((room_cost_eur, room.name, room.last_period_efficiency))

                total_units_booked += yearly_units
                total_live_units += live_est

                prog = room.learning_progress_pct()
                acc = room.forecast_accuracy_pct()
                total_progress += prog
                total_accuracy += acc
                preheat = room.predicted_preheat_minutes(indoor_t, indoor_t + 2.0, fc_temp, self._forecast_sunny)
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
                    if act["tip_key"] not in self.snoozed_tips:
                        actionable_tips.append(act)
                for t in r_tips:
                    if not any(a["description"] == t and a["tip_key"] in self.snoozed_tips for a in r_actions):
                        all_tips.append(t)
                if r_sched_lines:
                    schedule_blocks.extend(r_sched_lines)

                detail_blocks.append(room.detail_report(indoor_t, fc_temp, unit_price, self._forecast_sunny))

                min_t = f"{room.learned_min_temp:.1f}" if room.learned_min_temp is not None else "–"
                max_t = f"{room.learned_max_temp:.1f}" if room.learned_max_temp is not None else "–"

                cost_rows.append(
                    f"| {r_heat_state} **{room.name}** | {round(room_total_units)} | {room_cost_eur:.2f} € | {live_hours:.1f}h |"
                )
                ml_rows.append(f"| **{room.name}** | {prog}% ({acc}%) | {insul} | {preheat}m | {min_t}/{max_t} |")
                powercalc_rows.append(f"| **{room.name}** | {pc_cur} | **{pc_target}** | {room.powercalc_kwh_since_booking:.1f} kWh |")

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
                    "cool_rate": round(room.predicted_cool_rate(indoor_t, fc_temp, self._forecast_sunny), 2),
                    "anomaly": room.anomaly_warning,
                }
            except Exception as err:
                _LOGGER.debug("Fehler Raum-Snapshot %s: %s", room.name, err)

        self._pending_actionable_tips = actionable_tips
        tip_labels = [t["label"] for t in actionable_tips]
        if tip_labels and self.selected_tip_label not in tip_labels:
            self.selected_tip_label = tip_labels[0]
        elif not tip_labels:
            self.selected_tip_label = "Keine offenen Tipps"

        history_labels = [h["label"] for h in reversed(self.reading_history)]
        if history_labels and self.selected_history_label not in history_labels:
            self.selected_history_label = history_labels[0]
            self._sync_history_correction_value()
        elif not history_labels:
            self.selected_history_label = "Noch keine Historie"

        num_rooms = max(1, len(self.rooms))
        avg_progress = round(total_progress / num_rooms)
        avg_accuracy = round(total_accuracy / num_rooms)
        total_units = total_units_booked + total_live_units

        # Adaptive Daily, Monthly & VDI-2067 Annual Forecast
        m_idx = local_now.month - 1
        fixed_today = monthly_fixed / days_in_month
        fixed_month = monthly_fixed * (local_now.day / days_in_month)
        fixed_ytd = monthly_fixed * (day_of_year / 30.4375)
        prepaid_ytd = monthly_prepay * (day_of_year / 30.4375)

        cost_today = round((self.daily_units_acc * unit_price) + fixed_today, 2)
        cost_month = round((self.monthly_units_acc * unit_price) + fixed_month, 2)
        cost_ytd = round((total_units * unit_price) + fixed_ytd, 2)
        balance_ytd = round(prepaid_ytd - cost_ytd, 2)

        vdi_passed = sum(VDI_MONTHLY_WEIGHTS[:m_idx]) + (VDI_MONTHLY_WEIGHTS[m_idx] * (local_now.day / days_in_month))
        vdi_passed = max(10.0, vdi_passed)
        if total_units > 0:
            annual_consumption_est = (total_units * unit_price) * (1000.0 / vdi_passed)
        else:
            month_proj_units = (self.monthly_units_acc / max(1, local_now.day)) * days_in_month
            annual_consumption_est = (month_proj_units * unit_price) * (1000.0 / max(13.0, VDI_MONTHLY_WEIGHTS[m_idx]))
        annual_forecast = round(annual_consumption_est + (12.0 * monthly_fixed), 2)

        real_bookings = sum(1 for h in self.reading_history if not h.get("is_legacy"))
        calib_source = f"Kalibriert ({real_bookings} Ablesung)" if real_bookings > 0 else "Powercalc-Schätzung"
        heat_state_txt = "🔥 Aktiv" if any_actively_heating else "⏸️ Alle aus / Spar"

        period_md = (
            "| Zeitraum | Verbrauch | Fixkosten | Gesamt |\n"
            "| :--- | :---: | :---: | :---: |\n"
            f"| **Heute** | {self.daily_units_acc:.1f} Einh. ({self.daily_units_acc * unit_price:.2f} €) | {fixed_today:.2f} € | **{cost_today:.2f} €** |\n"
            f"| **Monat** | {self.monthly_units_acc:.1f} Einh. ({self.monthly_units_acc * unit_price:.2f} €) | {fixed_month:.2f} € | **{cost_month:.2f} €** |\n"
            f"| **Jahr bisher** | {total_units:.0f} Einh. ({total_units * unit_price:.2f} €) | {fixed_ytd:.2f} € | **{cost_ytd:.2f} €** |\n"
            f"| **VDI-Jahresprognose** | – | {12 * monthly_fixed:.0f} € | **{annual_forecast:.2f} €** |\n\n"
            f"Datenbasis: `{calib_source}` · Heizbetrieb: `{heat_state_txt}`"
        )

        total_consumption_eur = max(0.01, sum(c for c, _, _ in room_costs_for_rank))
        eff_rows = ["| Raum | Anteil | Spar (-1°C/Mon) | Effizienz |", "| :--- | :---: | :---: | :---: |"]
        for r_eur, r_name, r_eff in sorted(room_costs_for_rank, reverse=True):
            share = round((r_eur / total_consumption_eur) * 100)
            save_1c = round(((r_eur / day_of_year) * 30.4375) * 0.07, 2)
            eff_txt = f"{r_eff:.2f}" if r_eff > 0 else "–"
            eff_rows.append(f"| **{r_name}** | {share}% | ~{save_1c:.2f} € | {eff_txt} |")

        if self.reading_history:
            hist_rows = ["| Nr. & Datum | Einh. | Kosten | Details pro Raum |", "| :--- | :---: | :---: | :--- |"]
            for h in reversed(self.reading_history[-15:]):
                r_parts = [
                    f"{rs['name']}: {rs['old_reading']:.0f}→{rs['new_reading']:.0f} (+{rs['delta_units']:.0f})"
                    for rs in h.get("rooms", {}).values()
                ]
                hist_rows.append(
                    f"| **{h['label']}** | +{h['total_delta_units']:.0f} | **{h['total_cost_eur']:.2f} €** | "
                    + " · ".join(r_parts) + " |"
                )
            history_md = "\n".join(hist_rows)
        else:
            history_md = "Noch keine Verbuchungen vorhanden."

        cost_table = "| Raum | Einh. | Kosten | Aktiv |\n| :--- | :---: | :---: | :---: |\n" + "\n".join(cost_rows)
        ml_table = "| Raum | Lern (Treffer) | Dämm | +2°C | Min/Max |\n| :--- | :---: | :---: | :---: | :---: |\n" + "\n".join(ml_rows)
        pc_table = "| Raum | max_watt | Empfehlung | PC kWh |\n| :--- | :---: | :---: | :---: |\n" + "\n".join(powercalc_rows)
        vent_table = "| Raum | CO₂ | Feuchte | Status |\n| :--- | :---: | :---: | :--- |\n" + "\n".join(air_rows)

        if not all_tips:
            all_tips = [
                "🟢 Noch keine statistisch sicheren Abweichungen erkannt (Tipps erscheinen erst bei hoher Modell-Sicherheit)."
            ]

        sched_md = "\n\n---\n\n".join(schedule_blocks) if schedule_blocks else "Keine aktiven Scheduler-Pläne gefunden."
        next_tip_summary = f"{len(actionable_tips)} qualifizierte(r) Tipp(s)" if actionable_tips else "Kein offener Tipp"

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
