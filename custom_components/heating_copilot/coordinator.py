"""Coordinator for Heating Copilot & Techem Manager."""

from __future__ import annotations

from datetime import datetime, timedelta
import logging
import re
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import Event, HomeAssistant, callback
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
)
from .ml_engine import RoomMLState

_LOGGER = logging.getLogger(__name__)


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_") or "room"


class HeatingCopilotCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Manage local ML training, Techem calibration, and billing metrics."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, name=DOMAIN, update_interval=timedelta(seconds=60))
        self.entry = entry
        self._store = Store(hass, STORAGE_VERSION, STORAGE_KEY)
        self.rooms: dict[str, RoomMLState] = {}
        self._last_tick: datetime = dt_util.utcnow()
        self._last_reminder_sent: datetime | None = None
        self._unsub_state: Any = None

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

    async def async_initialize(self) -> None:
        """Load saved ML models and initialize configured rooms."""
        stored = await self._store.async_load()
        saved_rooms: dict[str, Any] = {}
        if isinstance(stored, dict):
            saved_rooms = stored.get("rooms", {})
            rem_iso = stored.get("last_reminder_sent")
            if rem_iso:
                self._last_reminder_sent = dt_util.parse_datetime(rem_iso)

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
            }
        )

    def async_shutdown(self) -> None:
        if self._unsub_state:
            self._unsub_state()
            self._unsub_state = None

    @callback
    def _handle_climate_change(self, event: Event) -> None:
        """Detect manual user temperature adjustments (ignoring Scheduler/automations)."""
        if event.context.user_id is None:
            return
        entity_id = event.data.get("entity_id")
        old_st = event.data.get("old_state")
        new_st = event.data.get("new_state")
        if not entity_id or not old_st or not new_st:
            return
        if new_st.state == "off":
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
                        dt_util.now(),
                        old_t,
                        new_t,
                        self._get_outdoor_temp(),
                    )
                    self.hass.async_create_task(self._async_save_storage())
                break

    async def async_set_pending_reading(self, room_id: str, value: float) -> None:
        if room_id in self.rooms:
            self.rooms[room_id].pending_reading = float(value)
            await self._async_save_storage()
            self.async_set_updated_data(self._build_snapshot())

    async def async_book_all_readings(self) -> None:
        """Book all entered Techem readings and recalibrate Powercalc targets."""
        now_utc = dt_util.utcnow()
        kwh_per_unit = float(self._opt(CONF_KWH_PER_UNIT, DEFAULT_KWH_PER_UNIT))
        for room in self.rooms.values():
            room.book_reading(room.pending_reading, now_utc, kwh_per_unit)

        await self._async_save_storage()
        self.async_set_updated_data(self._build_snapshot())

    def _get_live_schedules_by_climate(self) -> dict[str, list[dict[str, Any]]]:
        """Scan active switch.schedule_* entities in Home Assistant."""
        result: dict[str, list[dict[str, Any]]] = {}
        try:
            for s_id in self.hass.states.async_entity_ids("switch"):
                if not s_id.startswith("switch.schedule_"):
                    continue
                st = self.hass.states.get(s_id)
                if not st or st.state != "on":
                    continue

                attrs = st.attributes
                actions = attrs.get("actions") or []
                target_climates: set[str] = set()
                target_temp: float | None = None

                for act in actions:
                    e_id = act.get("entity_id")
                    if e_id:
                        target_climates.add(e_id)
                    s_data = act.get("service_data") or {}
                    if "temperature" in s_data:
                        try:
                            target_temp = float(s_data["temperature"])
                        except (TypeError, ValueError):
                            pass

                raw_slots = attrs.get("timeslots") or []
                slots: list[dict[str, Any]] = []
                for slot in raw_slots:
                    start_s = slot.get("start", "00:00:00")[:5]
                    stop_s = slot.get("stop", "00:00:00")[:5]
                    t_val = target_temp
                    for s_act in slot.get("actions") or []:
                        s_data = s_act.get("service_data") or {}
                        if "temperature" in s_data:
                            try:
                                t_val = float(s_data["temperature"])
                            except (TypeError, ValueError):
                                pass
                    slots.append({"start": start_s, "stop": stop_s, "temp": t_val})

                nxt_str = "–"
                nxt_trigger = attrs.get("next_trigger")
                if nxt_trigger:
                    try:
                        nxt_dt = dt_util.parse_datetime(str(nxt_trigger))
                        if nxt_dt:
                            nxt_str = dt_util.as_local(nxt_dt).strftime("%a %H:%M")
                    except Exception:
                        pass

                entry = {
                    "entity_id": s_id,
                    "name": attrs.get("friendly_name") or s_id,
                    "weekdays": attrs.get("weekdays") or ["täglich"],
                    "slots": slots,
                    "next_trigger_str": nxt_str,
                }

                for c_id in target_climates:
                    result.setdefault(c_id, []).append(entry)
        except Exception as err:
            _LOGGER.debug("Fehler beim Lesen der Scheduler-Pläne: %s", err)

        return result

    async def _async_update_data(self) -> dict[str, Any]:
        """60s tick: count heating hours, run online SGD training, check reminders."""
        now_utc = dt_util.utcnow()
        dt_sec = max(1.0, min(180.0, (now_utc - self._last_tick).total_seconds()))
        self._last_tick = now_utc
        dt_min = dt_sec / 60.0
        outdoor_t = self._get_outdoor_temp()
        cur_hour_str = f"{dt_util.as_local(now_utc).hour:02d}"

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

                hvac_action = st.attributes.get("hvac_action")
                is_heating = hvac_action == "heating"

                win_ids = room.window_entities or ([room.window_entity] if room.window_entity else [])
                win_open = any(
                    (w_st := self.hass.states.get(wid)) is not None and w_st.state == "on"
                    for wid in win_ids
                )

                if is_heating:
                    room.heating_seconds_since_booking += dt_sec
                    room.heating_seconds_total += dt_sec

                if st.state == "heat" and not win_open and indoor_t is not None and target_t is not None:
                    if (target_t - indoor_t) >= 0.8:
                        room.underheat_minutes_week += dt_min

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

                    if is_heating and not win_open and obs_slope is not None and obs_slope < -0.15:
                        if target_t is not None and (target_t - indoor_t) >= 0.5:
                            room.boiler_off_minutes_week += dt_min
                            if not isinstance(room.boiler_off_hours, dict):
                                room.boiler_off_hours = {}
                            room.boiler_off_hours[cur_hour_str] = (
                                room.boiler_off_hours.get(cur_hour_str, 0) + round(dt_min)
                            )

                    room.train_physics_step(indoor_t, outdoor_t, is_heating, win_open, dt_min, obs_slope)
            except Exception as err:
                _LOGGER.debug("Fehler bei Raum-Update %s: %s", room.name, err)

        snapshot = self._build_snapshot()
        try:
            await self._check_reminder(snapshot, now_utc)
        except Exception:
            pass
        await self._async_save_storage()
        return snapshot

    async def _check_reminder(self, snapshot: dict[str, Any], now_utc: datetime) -> None:
        if not snapshot["reading_due"]:
            return
        notify_svc = str(self._opt(CONF_NOTIFY_SERVICE, DEFAULT_NOTIFY_SERVICE)).strip()
        if not notify_svc:
            return
        if self._last_reminder_sent and (now_utc - self._last_reminder_sent).total_seconds() < 86400:
            return

        svc = notify_svc.removeprefix("notify.")
        if self.hass.services.has_service("notify", svc):
            self._last_reminder_sent = now_utc
            await self.hass.services.async_call(
                "notify",
                svc,
                {
                    "title": "Techem Ablesung faellig",
                    "message": (
                        f"Seit {snapshot['days_since_reading']} Tagen keine neuen Techem-Staende verbucht. "
                        "Bitte im Dashboard eintragen, damit der Copilot weiterlernt."
                    ),
                },
                blocking=False,
            )

    def _build_snapshot(self) -> dict[str, Any]:
        now_utc = dt_util.utcnow()
        outdoor_t = self._get_outdoor_temp()
        unit_price = float(self._opt(CONF_UNIT_PRICE, DEFAULT_UNIT_PRICE))
        monthly_fixed = float(self._opt(CONF_MONTHLY_FIXED_COST, DEFAULT_MONTHLY_FIXED_COST))
        monthly_prepay = float(self._opt(CONF_MONTHLY_PREPAYMENT, DEFAULT_MONTHLY_PREPAYMENT))
        kwh_per_unit = float(self._opt(CONF_KWH_PER_UNIT, DEFAULT_KWH_PER_UNIT))
        reminder_days = int(self._opt(CONF_REMINDER_DAYS, DEFAULT_REMINDER_DAYS))
        day_of_year = max(1, now_utc.timetuple().tm_yday)

        live_schedules = self._get_live_schedules_by_climate()

        total_units_booked = 0.0
        total_live_units = 0.0
        total_progress = 0
        days_since_reading = 0
        all_tips: list[str] = []
        cost_rows: list[str] = []
        ml_rows: list[str] = []
        powercalc_rows: list[str] = []
        detail_blocks: list[str] = []
        schedule_blocks: list[str] = []
        room_costs_for_rank: list[tuple[float, str, float]] = []
        room_data: dict[str, dict[str, Any]] = {}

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

                if room.last_booked_reading >= room.baseline_reading:
                    yearly_units = room.last_booked_reading - room.baseline_reading
                else:
                    yearly_units = room.last_booked_reading

                live_hours = room.heating_seconds_since_booking / 3600.0
                live_est = live_hours * room.units_per_heating_hour if room.units_per_heating_hour > 0 else 0.0
                room_total_units = yearly_units + live_est
                room_cost_eur = round(room_total_units * unit_price, 2)
                room_costs_for_rank.append((room_cost_eur, room.name, room.last_period_efficiency))

                total_units_booked += yearly_units
                total_live_units += live_est

                prog = room.learning_progress_pct()
                total_progress += prog
                preheat = room.predicted_preheat_minutes(indoor_t, indoor_t + 2.0, outdoor_t) if indoor_t is not None else 25
                insul = room.insulation_score()

                pc_cur = "–"
                if room.powercalc_entity:
                    pc_st = self.hass.states.get(room.powercalc_entity)
                    if pc_st and pc_st.state not in ("unavailable", "unknown", "none"):
                        pc_cur = f"{pc_st.state}W"
                pc_target = f"{round(room.calibrated_watts)}W" if room.calibrated_watts > 0 else "Lernt"

                room_scheds = live_schedules.get(room.climate_entity, [])
                r_tips, r_sched_lines = room.generate_tips(indoor_t, outdoor_t, room_scheds)
                all_tips.extend(r_tips)
                if r_sched_lines:
                    schedule_blocks.extend(r_sched_lines)

                detail_blocks.append(room.detail_report(indoor_t, outdoor_t, unit_price))

                min_t = f"{room.learned_min_temp:.1f}" if room.learned_min_temp is not None else "–"
                max_t = f"{room.learned_max_temp:.1f}" if room.learned_max_temp is not None else "–"

                cost_rows.append(
                    f"| **{room.name}** | {round(room_total_units)} | {room_cost_eur:.2f} € | {live_hours:.1f}h |"
                )
                ml_rows.append(
                    f"| **{room.name}** | {prog}% | {insul} | {preheat}m | {min_t}/{max_t} |"
                )
                powercalc_rows.append(
                    f"| **{room.name}** | {pc_cur} | **{pc_target}** | {room.units_per_heating_hour:.2f}/h |"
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
                    "insulation_score": insul,
                    "preheat_min": preheat,
                    "calibrated_watts": round(room.calibrated_watts),
                    "units_per_hour": round(room.units_per_heating_hour, 3),
                    "heat_rate": round(room.predicted_heat_rate(indoor_t, outdoor_t), 2),
                    "cool_rate": round(room.predicted_cool_rate(indoor_t, outdoor_t), 2),
                    "anomaly": room.anomaly_warning,
                }
            except Exception as err:
                _LOGGER.debug("Fehler beim Erstellen der Raum-Snapshot-Daten für %s: %s", room.name, err)

        num_rooms = max(1, len(self.rooms))
        avg_progress = round(total_progress / num_rooms)
        total_units = total_units_booked + total_live_units

        fixed_ytd = monthly_fixed * (day_of_year / 30.4375)
        prepaid_ytd = monthly_prepay * (day_of_year / 30.4375)
        total_consumption_eur = max(0.01, sum(c for c, _, _ in room_costs_for_rank))
        cost_ytd = round((total_units * unit_price) + fixed_ytd, 2)
        balance_ytd = round(prepaid_ytd - cost_ytd, 2)
        annual_forecast = round((cost_ytd / day_of_year) * 365.0, 2)

        eff_rows = ["| Raum | Kostenanteil | Sparpotenzial (-1°C/Mon) | Wetter-Effizienz |", "| :--- | :---: | :---: | :---: |"]
        for r_eur, r_name, r_eff in sorted(room_costs_for_rank, reverse=True):
            share = round((r_eur / total_consumption_eur) * 100)
            save_1c = round(((r_eur / day_of_year) * 30.4375) * 0.07, 2)
            eff_txt = f"{r_eff:.2f}" if r_eff > 0 else "–"
            eff_rows.append(f"| **{r_name}** | {share}% | ~{save_1c:.2f} € | {eff_txt} |")

        cost_table = "| Raum | Einh. | Kosten | Aktiv |\n| :--- | :---: | :---: | :---: |\n" + "\n".join(cost_rows)
        ml_table = "| Raum | Lern | Dämm | +2°C | Min/Max |\n| :--- | :---: | :---: | :---: | :---: |\n" + "\n".join(ml_rows)
        pc_table = "| Raum | Powercalc | Empfehlung | Rate |\n| :--- | :---: | :---: | :---: |\n" + "\n".join(powercalc_rows)

        if not all_tips:
            all_tips = [
                "🟢 Noch keine Abweichungen erkannt – deine Scheduler-Pläne sitzen aktuell perfekt zu deinen gelernten Wohlfühl-Grenzen."
            ]

        sched_md = "\n\n---\n\n".join(schedule_blocks) if schedule_blocks else "Keine aktiven switch.schedule_*-Pläne gefunden."

        return {
            "total_units": round(total_units, 1),
            "cost_ytd": cost_ytd,
            "balance_ytd": balance_ytd,
            "annual_forecast": annual_forecast,
            "learning_progress": avg_progress,
            "days_since_reading": days_since_reading,
            "reading_due": days_since_reading >= reminder_days,
            "tips_markdown": "\n\n".join(all_tips),
            "cost_table": cost_table,
            "ml_table": ml_table,
            "powercalc_table": pc_table,
            "ml_detail_markdown": "\n\n---\n\n".join(detail_blocks),
            "efficiency_markdown": "\n".join(eff_rows),
            "scheduler_markdown": sched_md,
            "rooms": room_data,
        }
